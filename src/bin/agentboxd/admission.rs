//! Each batch has one durable intent. Candidates become charged together before
//! activation, and no exec request is allowed until all acknowledgements commit.
use crate::{
    catalog::{Machine, Used},
    now_ms,
    runtime::Runtime,
    shim::Control,
    store::{self, Assignment, Key, Slot},
};
use agentbox::protocol::{Error, Response, Warm, id};
use anyhow::{Result, ensure};
use serde_json::json;
use std::{
    collections::{HashSet, VecDeque},
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::time::{Instant, timeout, timeout_at};

#[derive(Default)]
pub struct Queue(Mutex<VecDeque<Ticket>>);
#[derive(Clone)]
struct Ticket {
    id: String,
    group: String,
    pooled: bool,
    policy: String,
    count: usize,
}
struct Waiting<'a> {
    queue: &'a Queue,
    ticket: Ticket,
}
impl Drop for Waiting<'_> {
    fn drop(&mut self) {
        self.queue
            .0
            .lock()
            .unwrap()
            .retain(|t| t.id != self.ticket.id);
    }
}
impl Queue {
    fn waiting_private(&self) -> bool {
        // A private request queued behind a warm request for the same
        // Group cannot run first. Blocking refill here would stall both.
        let q = self.0.lock().unwrap();
        let mut seen = HashSet::new();
        q.iter().any(|t| seen.insert(&t.group) && !t.pooled)
    }
    fn enter(&self, group: &str, pooled: bool, count: usize, policy: &str) -> Result<Waiting<'_>> {
        let ticket = Ticket {
            id: id(),
            group: group.to_owned(),
            pooled,
            policy: policy.to_owned(),
            count,
        };
        let mut q = self.0.lock().unwrap();
        if q.iter().filter(|t| t.group == group).count() >= 8 {
            return Err(Error::capacity().into());
        }
        q.push_back(ticket.clone());
        Ok(Waiting {
            queue: self,
            ticket,
        })
    }
}

#[test]
fn refill_respects_the_first_eligible_request_per_group() {
    let queue = Queue::default();
    let warm = queue.enter("a", true, 1, "policy").unwrap();
    let later = queue.enter("a", false, 1, "policy").unwrap();
    assert!(!later.turn(1));
    assert!(!queue.waiting_private());
    let other = queue.enter("b", false, 1, "policy").unwrap();
    assert!(queue.waiting_private() && other.turn(1));
    drop(other);
    assert!(!queue.waiting_private());
    drop(warm);
    assert!(queue.waiting_private() && later.turn(1));
}
impl Waiting<'_> {
    fn turn(&self, available: usize) -> bool {
        let q = self.queue.0.lock().unwrap();
        let mut seen = HashSet::new();
        // A later request from some other Group is blocked by its own
        // head. It cannot claim ready inventory or block the current head.
        for t in q.iter().filter(|t| seen.insert(&t.group)) {
            if t.id == self.ticket.id {
                return true;
            }
            if t.group == self.ticket.group
                || (t.pooled == self.ticket.pooled
                    && t.policy == self.ticket.policy
                    && available >= t.count)
            {
                return false;
            }
        }
        false
    }
    fn served(&self) {
        let mut q = self.queue.0.lock().unwrap();
        // Keep arrival order within a group and rotate a successful group behind its peers.
        let (mut first, last): (VecDeque<_>, VecDeque<_>) =
            q.drain(..).partition(|t| t.group != self.ticket.group);
        first.extend(last);
        *q = first;
    }
}

pub struct Batch<'a> {
    pub owner: &'a str,
    pub token: &'a str,
    pub group: &'a str,
    pub key: &'a Key,
    pub names: &'a [String],
    pub machine: &'a Machine,
    pub retention: Option<crate::session::Intent<'a>>,
    pub shared: Option<&'a [String]>,
    pub pooled: bool,
    pub warm: Warm,
    pub timeout_s: u32,
    pub lease_s: u32,
}

enum Decision {
    Joined(Response),
    Launch(Vec<Slot>),
    Bind(Vec<Assignment>),
    Wait,
}

#[derive(Default)]
pub struct Backoff {
    failures: u32,
    retry: Option<Instant>,
}
impl Backoff {
    pub fn failed(&mut self) {
        self.failures = (self.failures + 1).min(6);
        self.retry = Some(Instant::now() + Duration::from_secs(1 << self.failures));
    }
    pub fn available(&self) -> bool {
        self.retry.is_none_or(|end| Instant::now() >= end)
    }
}

/// Pending teardown can reduce the number of *additional* evictions. It
/// cannot increase free capacity. Stop waiting on a stalled teardown after
/// one normal Linux cleanup budget, but keep charging it until confirmed.
fn projected(slots: &[Slot], now: i64) -> Used {
    let mut used = Used::total(slots);
    for s in slots {
        if (s.state == "retiring" || (s.state == "draining" && !s.reusable))
            && now.saturating_sub(s.changed_ms) < 5000
        {
            used.subtract(s);
        }
    }
    used
}

#[test]
fn pending_cleanup_only_offsets_new_evictions() -> Result<()> {
    let db = rusqlite::Connection::open_in_memory()?;
    db.execute_batch(include_str!("schema.sql"))?;
    let first = store::add_slot(&db, true, false, "policy", 768, 1)?;
    let second = store::add_slot(&db, true, false, "policy", 768, 1)?;
    store::retire(&db, &first.id)?;
    let since = store::slot(&db, &first.id)?.changed_ms;
    let current = store::slots(&db)?;
    assert_eq!(projected(&current, since + 50).slots, 1);
    assert_eq!(projected(&current, since + 50).mib, 768);
    assert_eq!(projected(&current, since + 5000).slots, 2);
    store::retire(&db, &second.id)?;
    assert_eq!(projected(&store::slots(&db)?, since + 100).vcpus, 0);
    assert_eq!(store::slots(&db)?.len(), 2);
    Ok(())
}

impl Runtime {
    pub(super) fn boot_delay(&self, pooled: bool) -> std::sync::MutexGuard<'_, Backoff> {
        let delay = if pooled {
            &self.backoff
        } else {
            &self.private_backoff
        };
        delay.lock().unwrap()
    }

    fn make_room(
        &self,
        db: &rusqlite::Connection,
        slots: &[Slot],
        machine: &Machine,
        missing: usize,
        demand: bool,
        candidate: impl Fn(&Slot) -> bool,
    ) -> Result<()> {
        let mut used = projected(slots, now_ms());
        let mut evict = Vec::new();
        for s in slots.iter().filter(|s| s.state == "ready" && candidate(s)) {
            if self.cfg.free(machine, used) >= missing {
                break;
            }
            evict.push(s);
            used.subtract(s);
        }
        let parked = if demand && self.cfg.free(machine, used) < missing {
            crate::session::parked(db)?
        } else {
            vec![]
        };
        for s in &parked {
            if self.cfg.free(machine, used) >= missing {
                break;
            }
            used.subtract(s);
            evict.push(s);
        }
        // If active leases prevent admission, keep useful warm inventory.
        if self.cfg.free(machine, used) >= missing {
            for slot in evict {
                store::retire(db, &slot.id)?;
            }
        }
        Ok(())
    }

    fn stock(
        &self,
        db: &rusqlite::Connection,
        count: usize,
        automatic: bool,
        machine: &Machine,
    ) -> Result<Vec<Slot>> {
        if !self.cfg.pool_admitting() || store::pool_gate(db)?.blocked {
            if automatic {
                return Ok(vec![]);
            }
            return Err(Error::denied().into());
        }
        let memory = self.cfg.memory_headroom();
        if memory.blocked() && automatic {
            return Ok(vec![]);
        }
        memory.admit()?;
        if self.queue.waiting_private() || !self.boot_delay(true).available() {
            return Ok(vec![]);
        }
        let slots = store::slots(db)?;
        let stocked = slots
            .iter()
            .filter(|s| {
                s.pooled
                    && machine.accepts(s)
                    && matches!(s.state.as_str(), "preparing" | "ready" | "resetting")
            })
            .count();
        let missing = count.saturating_sub(stocked);
        let free = self.cfg.free(machine, Used::total(&slots));
        let max_launch = memory.launches(&slots, machine.slot_mib);
        if !automatic && max_launch < missing.min(free) {
            return Err(Error::new("MemoryPressure", "insufficient memory for prewarming").into());
        }
        let mut need = missing.min(free).min(max_launch);
        if automatic {
            // A timed-out private request can leave an unleased VM behind.
            // Once private waiters have gone, reclaim only the shortfall.
            if missing > free {
                self.make_room(db, &slots, machine, missing, false, |s| !s.pooled)?;
            }
            let starting = slots.iter().filter(|s| s.state == "preparing").count();
            need = need.min(3_usize.saturating_sub(starting));
        }
        (0..need)
            .map(|_| {
                store::add_slot(
                    db,
                    true,
                    self.cfg.pool.max_resets > 0,
                    &machine.policy,
                    machine.slot_mib,
                    machine.image.vcpus,
                )
            })
            .collect()
    }

    /// Fill spare capacity in the background. Never satisfy a strict warm
    /// request by allocating a VM on that request's admission path.
    pub fn replenish(self: &Arc<Self>) -> Result<()> {
        let target = self.cfg.pool.target;
        if target == 0 || !self.cfg.pool_admitting() || self.cfg.storage_pressure()? {
            return Ok(());
        }
        let slots = self.db.write(|db| {
            let slots = self.stock(db, target, true, &self.cfg.catalog.primary)?;
            if !slots.is_empty() {
                store::audit(db, "replenish", json!({"target":target, "new":slots.len()}))?;
            }
            Ok(slots)
        })?;
        for slot in slots {
            self.prepare(slot);
        }
        Ok(())
    }

    pub fn prewarm(
        self: &Arc<Self>,
        owner: &str,
        group: &str,
        count: u32,
        key: &Key,
        machine: &Machine,
    ) -> Result<Response> {
        let mut builds = Vec::new();
        let response = self.db.local(key, |db| {
            let g = store::group(db, owner, group, true)?;
            if count as usize > self.cfg.free(machine, Used::default())
                || g["cpu"].as_u64().unwrap() < u64::from(count) * u64::from(machine.image.vcpus)
                || g["memory_mib"].as_u64().unwrap() < u64::from(count) * machine.slot_mib
            {
                return Err(Error::capacity().into());
            }
            builds = self.stock(db, count as usize, false, machine)?;
            store::audit(
                db,
                "prewarm",
                json!({"group":group,"count":count,"new":builds.len(),"policy":machine.policy}),
            )?;
            Ok(json!({"accepted":true}))
        })?;
        for slot in builds {
            self.prepare(slot);
        }
        Ok(response)
    }

    fn authorize_batch(&self, b: &Batch<'_>) -> Result<super::config::Identity> {
        let who = super::config::authenticate(&self.cfg.state, b.token)?;
        if who.principal != b.owner
            || !b.machine.permitted(&who)
            || (b.pooled && (!who.allows(self.cfg.pool) || !self.cfg.pool_admitting()))
        {
            return Err(Error::denied().into());
        }
        Ok(who)
    }

    fn group_room(&self, db: &rusqlite::Connection, b: &Batch<'_>, evict: bool) -> Result<bool> {
        let error = match store::check_budget(
            db,
            b.owner,
            b.group,
            b.names,
            b.machine.slot_mib,
            b.machine.image.vcpus,
        ) {
            Ok(()) => return Ok(true),
            Err(e)
                if e.downcast_ref::<Error>()
                    .is_some_and(|e| e.code == "CapacityExceeded") =>
            {
                e
            }
            Err(e) => return Err(e),
        };
        let g = store::group(db, b.owner, b.group, true)?;
        let required = b.names.len() as u64;
        let mut allocated = store::usage(db, b.group)?;
        let fits = |(cpu, mib): (u64, u64)| {
            cpu + required * u64::from(b.machine.image.vcpus) <= g["cpu"].as_u64().unwrap()
                && mib + required * b.machine.slot_mib <= g["memory_mib"].as_u64().unwrap()
        };
        for slot in store::slots(db)?.iter().filter(|s| {
            s.group.as_deref() == Some(b.group)
                && s.state == "retiring"
                && now_ms().saturating_sub(s.changed_ms) < 5000
        }) {
            allocated.0 -= u64::from(slot.vcpus);
            allocated.1 -= slot.reserved_mib;
        }
        let mut candidates = Vec::new();
        for slot in crate::session::parked(db)?
            .into_iter()
            .filter(|s| s.group.as_deref() == Some(b.group))
        {
            if fits(allocated) {
                break;
            }
            allocated.0 -= u64::from(slot.vcpus);
            allocated.1 -= slot.reserved_mib;
            candidates.push(slot.id);
        }
        if !fits(allocated) {
            return Err(error);
        }
        if evict {
            for sid in candidates {
                store::retire(db, &sid)?;
            }
        }
        Ok(false)
    }

    fn choose(&self, b: &Batch<'_>, ticket: &Waiting<'_>, epoch: u64) -> Result<Decision> {
        let who = self.authorize_batch(b)?;
        let memory = self.cfg.memory_headroom();
        memory.admit()?;
        if self.cfg.storage_pressure()? {
            return Err(Error::new("StoragePressure", "host storage below watermark").into());
        }
        self.db.write(|db| {
            if b.pooled && (!self.cfg.pool_admitting() || store::pool_epoch(db)? != epoch) {
                return Err(Error::denied().into());
            }
            store::group(db, b.owner, b.group, true)?;
            self.cfg
                .allow_policy(crate::resources::policy(db, b.group)?, &who)?;
            let count = b.names.len();
            if let Some(names) = b.shared {
                match crate::shared::existing(db, b, names)? {
                    crate::shared::Existing::Joined(reply) => return Ok(Decision::Joined(reply)),
                    crate::shared::Existing::Pending => return Ok(Decision::Wait),
                    crate::shared::Existing::Absent => store::check_names(db, b.group, names)?,
                }
            }
            if !self.group_room(db, b, true)? {
                return Ok(Decision::Wait);
            }
            let g = store::group(db, b.owner, b.group, true)?;
            let active = store::usage(db, b.group)?.0;
            if active
                + store::freezing(db, b.group)?
                + count as u64 * u64::from(b.machine.image.vcpus)
                > g["cpu"].as_u64().unwrap()
            {
                return Ok(Decision::Wait);
            }
            let slots = store::slots(db)?;
            let used = Used::total(&slots);
            if used.slots > self.cfg.slots
                || used.mib > self.cfg.host_mib
                || used.vcpus > self.cfg.host_vcpus
            {
                return Ok(Decision::Wait);
            }
            let matching = |s: &&Slot| {
                s.pooled == b.pooled
                    && b.machine.accepts(s)
                    && s.reusable == (b.pooled && self.cfg.pool.max_resets > 0)
            };
            let ready: Vec<_> = slots
                .iter()
                .filter(matching)
                .filter(|s| s.state == "ready")
                .collect();
            if !ticket.turn(ready.len()) {
                return Ok(Decision::Wait);
            }
            if ready.len() >= count {
                let mut options = Vec::new();
                for slot in ready.into_iter().take(count) {
                    let cpu = match self.cfg.cpu(slot) {
                        Ok(cpu) => cpu,
                        Err(_) => {
                            store::retire(db, &slot.id)?;
                            return Ok(Decision::Wait);
                        }
                    };
                    options.push((slot.clone(), cpu));
                }
                return Ok(Decision::Bind(store::bind(
                    db, b.group, &b.key.id, b.names, &options,
                )?));
            }
            // A launch stocks the host. It does not reserve a VM for this
            // ticket. Recompute the deficit if another batch binds first.
            if b.warm == Warm::Required
                || (b.pooled && self.queue.waiting_private())
                || !self.boot_delay(b.pooled).available()
            {
                return Ok(Decision::Wait);
            }
            let upcoming = slots
                .iter()
                .filter(matching)
                .filter(|s| matches!(s.state.as_str(), "preparing" | "resetting"))
                .count();
            let missing = count.saturating_sub(ready.len() + upcoming);
            let free = self.cfg.free(b.machine, used);
            if missing > free {
                self.make_room(db, &slots, b.machine, missing, true, |s| !matching(&s))?;
                return Ok(Decision::Wait);
            }
            if missing == 0 {
                return Ok(Decision::Wait);
            }
            ensure!(
                missing <= memory.launches(&slots, b.machine.slot_mib),
                Error::new("MemoryPressure", "insufficient memory for batch")
            );
            let mut builds = Vec::new();
            for _ in 0..missing {
                builds.push(store::add_slot(
                    db,
                    b.pooled,
                    b.pooled && self.cfg.pool.max_resets > 0,
                    &b.machine.policy,
                    b.machine.slot_mib,
                    b.machine.image.vcpus,
                )?);
            }
            Ok(Decision::Launch(builds))
        })
    }
    async fn commit_batch(&self, b: &Batch<'_>, bindings: &[Assignment]) -> Result<Response> {
        self.cfg.memory_headroom().admit()?;
        for a in bindings {
            if let Some(leaf) = self.cfg.leaf(&a.slot) {
                leaf.transition(Default::default(), a.slot.resources)?;
            }
            let status = self
                .cfg
                .rpc(
                    &a.slot,
                    Control::Bind {
                        lease: a.agent.clone(),
                        generation: a.slot.generation,
                    },
                )
                .await?;
            self.cfg
                .validate_status(&a.slot, &status, "bound", Some(&a.agent))?;
        }
        let expires = now_ms() + i64::from(b.lease_s) * 1000;
        let credential = super::config::credential_id(b.token)?;
        for a in bindings {
            let status = self
                .cfg
                .rpc(
                    &a.slot,
                    Control::Activate {
                        lease: a.agent.clone(),
                        until_ms: expires,
                        credential,
                        shared: b.shared.is_some(),
                    },
                )
                .await?;
            self.cfg
                .validate_status(&a.slot, &status, "leased", Some(&a.agent))?;
            ensure!(status.until_ms == Some(expires), "wrong cutoff");
        }
        self.db.write(|db| {
            let who = self.authorize_batch(b)?;
            self.cfg.memory_headroom().admit()?;
            self.cfg
                .allow_policy(crate::resources::policy(db, b.group)?, &who)?;
            if b.pooled {
                store::pool_epoch(db)?;
            }
            ensure!(expires > now_ms(), "expired before commit");
            let sharing = b
                .shared
                .map(|names| crate::shared::Join { names, credential });
            let reply = store::activate(db, b.key, b.group, bindings, expires, sharing)?;
            if let Some(intent) = &b.retention {
                ensure!(bindings.len() == 1 && !b.pooled, "invalid retained lease");
                intent.register(db, b.group, &bindings[0].agent)?;
            }
            Ok(reply)
        })
    }
    async fn wait_for_batch(self: &Arc<Self>, b: &Batch<'_>, epoch: u64) -> Result<Response> {
        if b.names.len() > self.cfg.free(b.machine, Used::default()) {
            return Err(Error::capacity().into());
        }
        let ticket = self
            .queue
            .enter(b.group, b.pooled, b.names.len(), &b.machine.policy)?;
        let deadline = Instant::now() + Duration::from_secs(b.timeout_s.into());
        loop {
            if Instant::now() >= deadline {
                return Err(Error::new(
                    "PoolTimeout",
                    "batch could not be admitted before deadline",
                )
                .into());
            }
            let changed = self.changed.notified();
            match self.choose(b, &ticket, epoch)? {
                Decision::Joined(reply) => return Ok(reply),
                Decision::Wait => (),
                Decision::Launch(slots) => {
                    for slot in slots {
                        self.prepare(slot);
                    }
                }
                Decision::Bind(bindings) => {
                    ticket.served();
                    drop(ticket);
                    self.changed.notify_waiters();
                    let result = timeout_at(deadline, self.commit_batch(b, &bindings)).await;
                    if let Ok(Ok(response)) = result {
                        if b.pooled && self.cfg.pool.refills_on_claim() {
                            self.wake_supervisor();
                        }
                        return Ok(response);
                    }
                    self.db.write(|db| {
                        for a in &bindings {
                            store::retire(db, &a.slot.id)?;
                        }
                        store::audit(
                            db,
                            "batch_aborted",
                            json!({"group":b.group,"batch":b.key.id}),
                        )
                    })?;
                    if let Ok(Err(err)) = result
                        && err.is::<Error>()
                    {
                        return Err(err);
                    }
                    return Err(Error::new(
                        "IsolationUnavailable",
                        "could not verify the full batch",
                    )
                    .into());
                }
            }
            let delay =
                Duration::from_millis(50).min(deadline.saturating_duration_since(Instant::now()));
            let _ = timeout(delay, changed).await;
        }
    }
    pub async fn admit(self: &Arc<Self>, b: Batch<'_>) -> Result<Response> {
        let mut epoch = 0;
        if let Some(response) = self.db.write(|db| {
            if let Some(cached) = b.key.cached(db)? {
                return Ok(Some(cached));
            }
            if b.shared.is_none() {
                self.group_room(db, &b, false)?;
            } else {
                store::group(db, b.owner, b.group, true)?;
            }
            if b.pooled {
                epoch = store::pool_epoch(db)?;
            }
            b.key.begin(db)?;
            Ok(None)
        })? {
            return Ok(response);
        }
        match self.wait_for_batch(&b, epoch).await {
            Ok(response) => Ok(response),
            Err(e) => {
                let response = super::server::failure(e);
                self.db.write(|db| b.key.finish(db, &response))?;
                Ok(response)
            }
        }
    }
}

//! Each batch has one durable intent. Candidates become charged together before
//! activation, and no exec request is allowed until all acknowledgements commit.
use crate::{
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
    fn enter(&self, group: &str, pooled: bool, count: usize) -> Result<Waiting<'_>> {
        let ticket = Ticket {
            id: id(),
            group: group.to_owned(),
            pooled,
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
    let warm = queue.enter("a", true, 1).unwrap();
    let later = queue.enter("a", false, 1).unwrap();
    assert!(!later.turn(1));
    assert!(!queue.waiting_private());
    let other = queue.enter("b", false, 1).unwrap();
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
                || (t.pooled == self.ticket.pooled && available >= t.count)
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
    pub pooled: bool,
    pub warm: Warm,
    pub timeout_s: u32,
    pub lease_s: u32,
}

enum Decision {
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
fn evictions(slots: &[Slot], shortage: usize, now: i64) -> usize {
    let pending = slots
        .iter()
        .filter(|s| {
            (s.state == "retiring" || (s.state == "draining" && !s.reusable))
                && now.saturating_sub(s.changed_ms) < 5000
        })
        .count();
    shortage.saturating_sub(pending)
}

#[test]
fn pending_cleanup_only_offsets_new_evictions() -> Result<()> {
    let db = rusqlite::Connection::open_in_memory()?;
    db.execute_batch(include_str!("schema.sql"))?;
    let first = store::add_slot(&db, true, false, "policy", 768)?;
    let second = store::add_slot(&db, true, false, "policy", 768)?;
    store::retire(&db, &first.id)?;
    let since = store::slot(&db, &first.id)?.changed_ms;
    let current = store::slots(&db)?;
    assert_eq!(evictions(&current, 1, since + 50), 0);
    assert_eq!(evictions(&current, 2, since + 50), 1);
    assert_eq!(evictions(&current, 1, since + 5000), 1);
    store::retire(&db, &second.id)?;
    assert_eq!(evictions(&store::slots(&db)?, 1, since + 100), 0);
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

    fn stock(&self, db: &rusqlite::Connection, count: usize, automatic: bool) -> Result<Vec<Slot>> {
        if !self.cfg.pool_admitting() || store::pool_gate(db)?.blocked {
            if automatic {
                return Ok(vec![]);
            }
            return Err(Error::denied().into());
        }
        if self.queue.waiting_private() || !self.boot_delay(true).available() {
            return Ok(vec![]);
        }
        let slots = store::slots(db)?;
        let stocked = slots
            .iter()
            .filter(|s| {
                s.pooled
                    && s.policy == self.cfg.policy
                    && matches!(s.state.as_str(), "preparing" | "ready" | "resetting")
            })
            .count();
        let missing = count.saturating_sub(stocked);
        let free = self.cfg.slots.saturating_sub(slots.len());
        let mut need = missing.min(free);
        if automatic {
            // A timed-out private request can leave an unleased VM behind.
            // Once private waiters have gone, reclaim only the shortfall.
            if missing > free {
                for old in slots
                    .iter()
                    .filter(|s| !s.pooled && s.state == "ready")
                    .take(evictions(&slots, missing - free, now_ms()))
                {
                    store::retire(db, &old.id)?;
                }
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
                    &self.cfg.policy,
                    self.cfg.slot_mib,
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
            let slots = self.stock(db, target, true)?;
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
    ) -> Result<Response> {
        let mut builds = Vec::new();
        let response = self.db.local(key, |db| {
            let g = store::group(db, owner, group, true)?;
            if g["cpu"].as_u64().unwrap() < u64::from(count)
                || g["memory_mib"].as_u64().unwrap() < u64::from(count) * self.cfg.slot_mib
            {
                return Err(Error::capacity().into());
            }
            builds = self.stock(db, count as usize, false)?;
            store::audit(
                db,
                "prewarm",
                json!({"group":group,"count":count,"new":builds.len()}),
            )?;
            Ok(json!({"accepted":true}))
        })?;
        for slot in builds {
            self.prepare(slot);
        }
        Ok(response)
    }

    fn authorize_batch(&self, b: &Batch<'_>) -> Result<()> {
        let who = super::config::authenticate(&self.cfg.state, b.token)?;
        if who.principal != b.owner
            || (b.pooled && (!who.allows(self.cfg.pool) || !self.cfg.pool_admitting()))
        {
            return Err(Error::denied().into());
        }
        Ok(())
    }

    fn choose(&self, b: &Batch<'_>, ticket: &Waiting<'_>, epoch: u64) -> Result<Decision> {
        if self.cfg.storage_pressure()? {
            return Err(Error::new("StoragePressure", "host storage below watermark").into());
        }
        self.db.write(|db| {
            if b.pooled && (!self.cfg.pool_admitting() || store::pool_epoch(db)? != epoch) {
                return Err(Error::denied().into());
            }
            let count = b.names.len();
            store::check_budget(db, b.owner, b.group, b.names, self.cfg.slot_mib)?;
            let g = store::group(db, b.owner, b.group, true)?;
            let active = store::usage(db, b.group)?.0;
            if active + store::freezing(db, b.group)? + count as u64 > g["cpu"].as_u64().unwrap() {
                return Ok(Decision::Wait);
            }
            let slots = store::slots(db)?;
            if slots.len() > self.cfg.slots {
                return Ok(Decision::Wait);
            }
            let matching = |s: &&Slot| {
                s.pooled == b.pooled
                    && s.policy == self.cfg.policy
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
            let free = self.cfg.slots.saturating_sub(slots.len());
            if missing > free {
                for old in slots
                    .iter()
                    .filter(|slot| slot.state == "ready" && !matching(slot))
                    .take(evictions(&slots, missing - free, now_ms()))
                {
                    store::retire(db, &old.id)?;
                }
                return Ok(Decision::Wait);
            }
            if missing == 0 {
                return Ok(Decision::Wait);
            }
            let mut builds = Vec::new();
            for _ in 0..missing {
                builds.push(store::add_slot(
                    db,
                    b.pooled,
                    b.pooled && self.cfg.pool.max_resets > 0,
                    &self.cfg.policy,
                    self.cfg.slot_mib,
                )?);
            }
            Ok(Decision::Launch(builds))
        })
    }
    async fn commit_batch(&self, b: &Batch<'_>, bindings: &[Assignment]) -> Result<Response> {
        for a in bindings {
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
                    },
                )
                .await?;
            self.cfg
                .validate_status(&a.slot, &status, "leased", Some(&a.agent))?;
            ensure!(status.until_ms == Some(expires), "wrong cutoff");
        }
        self.db.write(|db| {
            self.authorize_batch(b)?;
            if b.pooled {
                store::pool_epoch(db)?;
            }
            ensure!(expires > now_ms(), "expired before commit");
            store::activate(db, b.key, b.group, bindings, expires)
        })
    }
    async fn wait_for_batch(self: &Arc<Self>, b: &Batch<'_>, epoch: u64) -> Result<Response> {
        if b.names.len() > self.cfg.slots {
            return Err(Error::capacity().into());
        }
        let ticket = self.queue.enter(b.group, b.pooled, b.names.len())?;
        let deadline = Instant::now() + Duration::from_secs(b.timeout_s.into());
        loop {
            if Instant::now() >= deadline {
                return Err(Error::new(
                    "PoolTimeout",
                    "batch could not be admitted before deadline",
                )
                .into());
            }
            self.authorize_batch(b)?;
            let changed = self.changed.notified();
            match self.choose(b, &ticket, epoch)? {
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
            store::check_budget(db, b.owner, b.group, b.names, self.cfg.slot_mib)?;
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

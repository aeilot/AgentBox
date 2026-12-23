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
    collections::VecDeque,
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
    reusable: bool,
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
    fn enter(&self, group: &str, reusable: bool, count: usize) -> Result<Waiting<'_>> {
        let ticket = Ticket {
            id: id(),
            group: group.to_owned(),
            reusable,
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
impl Waiting<'_> {
    fn turn(&self, available: usize) -> bool {
        let q = self.queue.0.lock().unwrap();
        for t in q.iter() {
            if t.id == self.ticket.id {
                return true;
            }
            if t.group == self.ticket.group
                || (t.reusable == self.ticket.reusable && available >= t.count)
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
    pub reusable: bool,
    pub warm: Warm,
    pub timeout_s: u32,
    pub lease_s: u32,
}

enum Decision {
    Launch(Vec<Slot>),
    Bind(Vec<Assignment>),
    Wait,
}

impl Runtime {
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
            let slots = store::slots(db)?;
            let stocked = slots
                .iter()
                .filter(|s| {
                    s.reusable
                        && s.policy == self.cfg.policy
                        && matches!(s.state.as_str(), "preparing" | "ready" | "resetting")
                })
                .count();
            let need = (count as usize)
                .saturating_sub(stocked)
                .min(self.cfg.slots.saturating_sub(slots.len()));
            for _ in 0..need {
                builds.push(store::add_slot(
                    db,
                    true,
                    &self.cfg.policy,
                    self.cfg.slot_mib,
                )?);
            }
            store::audit(
                db,
                "prewarm",
                json!({"group":group,"count":count,"new":need}),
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
        if who.principal != b.owner || (b.reusable && !who.global) {
            return Err(Error::denied().into());
        }
        Ok(())
    }

    fn choose(&self, b: &Batch<'_>, ticket: &Waiting<'_>, may_launch: bool) -> Result<Decision> {
        self.db.write(|db| {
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
            let matching = |s: &&Slot| s.reusable == b.reusable && s.policy == self.cfg.policy;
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
            if b.warm == Warm::Required || !may_launch {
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
                    .take(missing - free)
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
                    b.reusable,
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
        for a in bindings {
            let status = self
                .cfg
                .rpc(
                    &a.slot,
                    Control::Activate {
                        lease: a.agent.clone(),
                        until_ms: expires,
                    },
                )
                .await?;
            self.cfg
                .validate_status(&a.slot, &status, "leased", Some(&a.agent))?;
            ensure!(status.until_ms == Some(expires), "wrong cutoff");
        }
        self.authorize_batch(b)?;
        ensure!(expires > now_ms(), "expired before commit");
        self.db
            .write(|db| store::activate(db, b.key, b.group, bindings, expires))
    }
    async fn wait_for_batch(self: &Arc<Self>, b: &Batch<'_>) -> Result<Response> {
        if b.names.len() > self.cfg.slots {
            return Err(Error::capacity().into());
        }
        let ticket = self.queue.enter(b.group, b.reusable, b.names.len())?;
        let deadline = Instant::now() + Duration::from_secs(b.timeout_s.into());
        let mut may_launch = true;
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
            match self.choose(b, &ticket, may_launch)? {
                Decision::Wait => (),
                Decision::Launch(slots) => {
                    for slot in slots {
                        self.prepare(slot);
                    }
                    may_launch = false;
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
        if let Some(response) = self.db.write(|db| {
            if let Some(cached) = b.key.cached(db)? {
                return Ok(Some(cached));
            }
            store::check_budget(db, b.owner, b.group, b.names, self.cfg.slot_mib)?;
            b.key.begin(db)?;
            Ok(None)
        })? {
            return Ok(response);
        }
        match self.wait_for_batch(&b).await {
            Ok(response) => Ok(response),
            Err(e) => {
                let response = super::server::failure(e);
                self.db.write(|db| b.key.finish(db, &response))?;
                Ok(response)
            }
        }
    }
}

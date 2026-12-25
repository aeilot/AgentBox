//! Reconciliation and VM lifecycle. Never hold a ledger transaction over an await.
use crate::{
    config::{self, Config},
    host, now_ms,
    shim::{Control, Rejection},
    store::{self, Slot, Store},
};
use anyhow::{Result, ensure};
use rusqlite::OptionalExtension;
use serde_json::json;
use std::{fs, io::Read, sync::Arc, time::Duration};
use tokio::{
    sync::Notify,
    task::JoinSet,
    time::{sleep, timeout},
};

pub struct Runtime {
    pub cfg: Config,
    pub db: Store,
    pub changed: Notify,
    supervisor: Notify,
    pub imports: tokio::sync::Semaphore,
    pub queue: super::admission::Queue,
    pub backoff: std::sync::Mutex<super::admission::Backoff>,
    pub private_backoff: std::sync::Mutex<super::admission::Backoff>,
}

// Called before the listener or supervisor starts, under the sole writer
// lock. Never wait for the operator lock while holding a SQLite transaction.
fn previous_boot(cfg: &Config, db: &Store, root: &str, boot: &str) -> Result<Vec<Slot>> {
    let (previous, inventory) = db.read(|db| {
        let prior = db
            .query_row("SELECT cgroup,boot FROM supervisor", [], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
            })
            .optional()?;
        Ok((prior, store::slots(db)?))
    })?;
    if inventory.is_empty() {
        return Ok(Vec::new());
    }
    let Some((old_root, old_boot)) = previous else {
        anyhow::bail!("missing host identity with outstanding reservations")
    };
    ensure!(
        old_root == root,
        "cannot change cgroup root with outstanding reservations"
    );
    if old_boot == boot {
        return Ok(Vec::new());
    }
    ensure!(
        cfg!(any(target_os = "linux", target_os = "macos"))
            && uuid::Uuid::parse_str(&old_boot)? != uuid::Uuid::parse_str(boot)?,
        "cannot establish a change of host boot"
    );
    if inventory.iter().any(|slot| slot.pooled) {
        config::update_pool(&cfg.state, config::PoolAction::Pause)?;
    }
    for slot in &inventory {
        host::discard_previous_boot(&cfg.state.join("slots"), slot, cfg.leaf(slot))?;
    }
    Ok(inventory)
}

impl Runtime {
    pub fn open(cfg: Config) -> Result<Arc<Self>> {
        let db = Store::open(&cfg.state.join("ledger.sqlite"))?;
        let root = cfg
            .cgroup
            .as_ref()
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_default();
        let boot = host::boot_id()?;
        let stale = previous_boot(&cfg, &db, &root, &boot)?;
        db.write(|db| {
            store::fail_interrupted_admissions(db)?;
            // A crash before this commit leaves the old boot record. Cleanup
            // of already absent files is idempotent. Only durable final CPU
            // readings survive, all other lost intervals are marked unknown.
            for slot in &stale {
                store::audit(db,"host_restart",json!({"slot":slot.id,"pooled":slot.pooled,
                    "generation":slot.generation,"final_cpu":slot.final_cpu}))?;
                store::retire(db,&slot.id)?;
                store::destroyed(db,&slot.id)?;
            }
            db.execute(
                "INSERT OR REPLACE INTO supervisor VALUES(1,?,?)",
                [&root, &boot],
            )?;
            store::audit(
                db,
                "start",
                json!({"boot":boot,"policy":cfg.catalog.primary.policy,"image":cfg.catalog.primary.image.digest,
                "runtime_version":env!("CARGO_PKG_VERSION"),"artifact_budget_bytes":cfg.artifact_budget_bytes,
                "workspace_budget_bytes":cfg.workspace_budget_bytes,
                "volume_budget_bytes":cfg.volume_budget_bytes,
                "min_available_memory_mib":cfg.min_available_memory_mib,
                "hvf_managed":cfg.catalog.primary.image.hvf_managed(),
                "hardened":cfg.catalog.primary.image.hardened,"capacity":cfg.slots,"slot_mib":cfg.catalog.primary.slot_mib,
                "profiles":cfg.catalog.describe(None), "host_vcpus":cfg.host_vcpus, "host_memory_mib":cfg.host_mib,
                "strategy":cfg.pool.strategy(),"warm_target":cfg.pool.target,"max_resets":cfg.pool.max_resets,
                "min_free_mib":cfg.min_free_mib,"min_free_inodes":cfg.min_free_inodes()}),
            )
        })?;
        Ok(Arc::new(Self {
            cfg,
            db,
            changed: Notify::new(),
            supervisor: Notify::new(),
            imports: tokio::sync::Semaphore::new(2),
            queue: Default::default(),
            backoff: Default::default(),
            private_backoff: Default::default(),
        }))
    }

    /// Compare the entire handover identity. An old watchdog cannot invalidate
    /// an instance that was revoked, verified and leased again during its RPC.
    pub fn retire_if_current(&self, old: &Slot, why: &str) -> Result<()> {
        self.quarantine(old, why, None)
    }

    fn quarantine(&self, old: &Slot, why: &str, error: Option<&anyhow::Error>) -> Result<()> {
        // Missing diagnostics must never keep a suspect slot in circulation.
        let step = error.and_then(|e| e.downcast_ref::<Rejection>());
        let oom_kills = self.cfg.leaf(old).and_then(|leaf| leaf.oom_kills().ok());
        self.db.write(|db| {
            let Ok(now) = store::slot(db, &old.id) else {
                return Ok(());
            };
            if now.state == old.state && now.agent == old.agent && now.generation == old.generation
            {
                store::audit(
                    db,
                    "quarantine",
                    json!({"slot":old.id,"generation":old.generation,"reason":why,
                        "shim":step,"oom_kills":oom_kills}),
                )?;
                // Include uncommitted resets found during crash recovery.
                if now.state == "resetting" && now.reusable {
                    store::audit(
                        db,
                        "pool_reset_fault",
                        json!({"quarantine_seq":db.last_insert_rowid()}),
                    )?;
                }
                store::retire(db, &old.id)?;
            }
            Ok(())
        })?;
        self.changed.notify_waiters();
        Ok(())
    }

    pub fn prepare(self: &Arc<Self>, slot: Slot) {
        let runtime = Arc::clone(self);
        tokio::spawn(async move {
            // A queued prewarm can lose its reservation during shutdown.
            // Do not start workers for, or log a boot failure against, a
            // reservation which has already been retired.
            let preparing = || {
                runtime.db.read(|db| {
                    Ok(db.query_row(
                        "SELECT EXISTS(SELECT 1 FROM slots WHERE id=? AND state='preparing')",
                        [&slot.id],
                        |row| row.get::<_, bool>(0),
                    )?)
                })
            };
            if !matches!(preparing(), Ok(true)) {
                return;
            }
            let start = async {
                let proof = timeout(Duration::from_secs(55), runtime.cfg.boot(&slot)).await??;
                runtime.db.write(|db| store::ready(db, &slot.id, &proof))
            }
            .await;
            if start.is_err() && matches!(preparing(), Ok(false)) {
                return;
            }
            {
                // A failure on the snapshot path must not throttle private boots.
                let mut delay = runtime.boot_delay(slot.pooled);
                if start.is_err() {
                    delay.failed();
                } else {
                    *delay = Default::default();
                }
            }
            if let Err(error) = start {
                let mut log = String::new();
                if let Ok(file) = fs::File::open(runtime.cfg.slot_dir(&slot).join("worker.log")) {
                    let _ = file.take(1024).read_to_string(&mut log);
                }
                eprintln!("slot {} boot: {error:#} {:?}", slot.id, log);
                if let Err(e) = runtime.retire_if_current(&slot, "boot_failed") {
                    eprintln!("boot cleanup: {e:#}");
                }
            }
            runtime.changed.notify_waiters();
        });
    }

    /// Run the next pass now. The supervisor stays the only reaper and the only
    /// source of automatic refills, with every admission check in that pass.
    pub(super) fn wake_supervisor(&self) {
        self.supervisor.notify_one();
    }

    pub fn release(self: &Arc<Self>, slot: Slot) {
        let runtime = Arc::clone(self);
        tokio::spawn(async move {
            if let Err(e) = runtime.drain(&slot).await {
                eprintln!("drain {}: {e:#}", slot.id);
                if let Err(e) = runtime.quarantine(&slot, "drain_unconfirmed", Some(&e)) {
                    eprintln!("drain cleanup: {e:#}");
                }
            }
        });
    }

    async fn drain(&self, slot: &Slot) -> Result<()> {
        let agent = slot
            .agent
            .clone()
            .ok_or_else(agentbox::protocol::Error::stale)?;
        let s = self
            .cfg
            .rpc(
                slot,
                Control::Drain {
                    lease: agent.clone(),
                },
            )
            .await?;
        self.cfg
            .validate_status(slot, &s, "drained", Some(&agent))?;
        ensure!(s.until_ms.is_none(), "retained lease cutoff");
        if let Some(leaf) = self.cfg.leaf(slot) {
            leaf.transition(slot.resources, Default::default())?;
        }
        let cpu = self.cfg.cpu(slot)?;
        let reset = slot.reusable
            && self.cfg.pool_admitting()
            && !self.cfg.memory_headroom().blocked()
            && slot.generation < self.cfg.pool.max_resets
            && !self.cfg.storage_pressure()?;
        let (resetting, reset) = self.db.write(|db| {
            store::revoked(db, slot, cpu)?;
            let reset = reset && !store::pool_gate(db)?.blocked;
            if !reset {
                store::retire(db, &slot.id)?;
            }
            Ok((store::slot(db, &slot.id)?, reset))
        })?;
        self.changed.notify_waiters();
        if !reset {
            // Wake the sole reaper after the ledger commit. Notify retains a
            // permit if a reconciliation pass is already in progress.
            self.wake_supervisor();
            return Ok(());
        }
        let result = async {
            let mut s = self
                .cfg
                .rpc(
                    slot,
                    Control::Reset {
                        generation: slot.generation,
                    },
                )
                .await?;
            ensure!(
                s.phase == "ready" && s.lease.is_none() && s.until_ms.is_none(),
                "incomplete reset"
            );
            self.cfg.check_members(&resetting, &s)?;
            // A second, independent query must still report this verified generation.
            let proof = s.proof;
            s = self.cfg.rpc(slot, Control::Status).await?;
            ensure!(
                s.proof == proof
                    && s.phase == "ready"
                    && s.lease.is_none()
                    && s.until_ms.is_none()
                    && self.cfg.pool_enabled(),
                "reset report changed"
            );
            self.cfg.check_members(&resetting, &s)?;
            self.db.write(|db| store::ready(db, &slot.id, &proof))
        }
        .await;
        if let Err(e) = result {
            eprintln!("reset {}: {e:#}", slot.id);
            self.quarantine(&resetting, "reset_failed", Some(&e))?;
        }
        self.changed.notify_waiters();
        Ok(())
    }

    async fn validate_live(&self, slot: &Slot) -> Result<()> {
        let due = self.db.read(|db| match &slot.agent {
            Some(agent) => Ok(Some(store::expires(db, agent)?)),
            None => Ok(None),
        })?;
        ensure!(due.is_none_or(|ms| ms > now_ms()), "lease deadline");
        let s = self.cfg.rpc(slot, Control::Status).await?;
        self.cfg
            .validate_status(slot, &s, &slot.state, slot.agent.as_deref())?;
        ensure!(due == s.until_ms, "lease deadline mismatch");
        Ok(())
    }
    async fn inspect(&self, slot: Slot, startup: bool) -> Result<()> {
        let age_ms = now_ms().saturating_sub(slot.changed_ms);
        match slot.state.as_str() {
            "retiring" => {
                self.cfg.teardown(&slot, &self.db).await?;
                self.db.write(|db| store::destroyed(db, &slot.id))?;
                self.changed.notify_waiters();
            }
            "ready" | "leased" => {
                let deleting = if let Some(g) = slot.group.as_ref() {
                    self.db.read(|db| store::is_deleting(db, g))?
                } else {
                    false
                };
                if deleting {
                    self.retire_if_current(&slot, "delete_in_progress")?;
                } else if self.validate_live(&slot).await.is_err() {
                    self.retire_if_current(&slot, "reconciliation")?;
                }
            }
            _ if startup || age_ms > 75000 => {
                self.retire_if_current(&slot, "incomplete_transition")?
            }
            _ => (),
        }
        Ok(())
    }
    pub async fn reconcile(self: &Arc<Self>, startup: bool) -> Result<()> {
        let mut workers = JoinSet::new();
        let slots = self.db.write(|db| {
            crate::session::reap(db, startup)?;
            crate::shared::reap(db, startup)?;
            let mut inventory = store::slots(db)?;
            // Shed one unowned VM at a time. Only after ready inventory is
            // gone may the oldest parked session be selected. Checkout and
            // retirement share this transaction. Active work is never evicted.
            let pressure = self.cfg.memory_headroom();
            if pressure.measured_low() && !inventory.iter().any(|s| s.state == "retiring") {
                let candidate = if let Some(slot) = inventory.iter().find(|s| s.state == "ready") {
                    Some(slot.id.clone())
                } else {
                    crate::session::parked(db)?.into_iter().next().map(|s| s.id)
                };
                if let Some(sid) = candidate {
                    store::retire(db, &sid)?;
                    inventory = store::slots(db)?;
                }
            }
            let paused = !self.cfg.pool_enabled();
            let draining = config::pool_draining(&self.cfg.state) || store::pool_gate(db)?.blocked;
            for slot in &mut inventory {
                // Operator fences and normal idle expiry are retirements. Mark
                // them before the first await so they cannot be bound again.
                let idle = slot.state == "ready"
                    && now_ms().saturating_sub(slot.changed_ms)
                        >= i64::from(self.cfg.idle_s) * 1000;
                // Maintenance admits no more work. Let live leases finish and
                // in-flight preparations settle before reclaiming the VM.
                let fenced = slot.pooled && (paused || (draining && slot.state == "ready"));
                if slot.state != "retiring" && (fenced || idle) {
                    store::retire(db, &slot.id)?;
                    *slot = store::slot(db, &slot.id)?;
                }
            }
            Ok(inventory)
        })?;
        for slot in slots {
            let runtime = Arc::clone(self);
            workers.spawn(async move { runtime.inspect(slot, startup).await });
        }
        while let Some(result) = workers.join_next().await {
            if let Err(e) = result? {
                eprintln!("reconciliation: {e:#}");
            }
        }
        self.db.write(store::finish_deletes)?;
        self.sample_active()?;
        self.changed.notify_waiters();
        Ok(())
    }
    pub async fn supervise(self: Arc<Self>) {
        loop {
            if let Err(e) = self.reconcile(false).await {
                eprintln!("supervision: {e:#}");
            } else if let Err(e) = self.replenish() {
                eprintln!("replenishment: {e:#}");
            }
            tokio::select! {
                _ = self.supervisor.notified() => (),
                _ = sleep(Duration::from_millis(250)) => (),
            }
        }
    }
}

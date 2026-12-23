//! A parked private VM remains charged to its original Group. The immutable
//! Agent ID identifies that charge. The rotating handle authorizes one checkout.
use crate::{
    admission::Batch,
    config::Identity,
    now_ms,
    runtime::Runtime,
    shim::Control,
    store::{self, Key, Slot},
    validate,
};
use agentbox::protocol::{Error, Response, Reuse, SessionCommand, Warm, id};
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::sync::Arc;

pub struct Intent<'a> {
    pub thread_key: &'a str,
    pub idle_s: u32,
}

impl Intent<'_> {
    pub fn register(&self, db: &Connection, gid: &str, agent: &str) -> Result<()> {
        db.execute(
            "INSERT INTO retained(gid,thread_key,agent,handle,idle_s) VALUES(?1,?2,?3,?3,?4)",
            params![gid, self.thread_key, agent, self.idle_s],
        )?;
        store::audit(
            db,
            "session_open",
            json!({"group":gid,"agent":agent,"idle_s":self.idle_s}),
        )
    }
}

/// Only for caller-supplied handles. Internal settlement always uses the Agent ID.
pub fn resolve(db: &Connection, gid: &str, handle: &str) -> Result<String> {
    // Internal accounting handles never authorize member execution.
    ensure!(!crate::shared::internal(db, gid, handle)?, Error::stale());
    let row = db
        .query_row(
            "SELECT agent,handle=?1 AND parked_ms IS NULL AND switching_ms IS NULL
           FROM retained WHERE gid=?2 AND (agent=?1 OR handle=?1)",
            params![handle, gid],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, bool>(1)?)),
        )
        .optional()?;
    match row {
        None => Ok(handle.to_owned()),
        Some((agent, true)) => Ok(agent),
        Some((_, false)) => Err(Error::stale().into()),
    }
}

// A receipt names this parking interval without revealing the next execution handle.
fn park_generation(handle: &str) -> String {
    hex::encode(Sha256::digest(handle.as_bytes()))
}

pub fn parked(db: &Connection) -> Result<Vec<Slot>> {
    let mut query = db.prepare(
        "SELECT s.id FROM slots s JOIN retained r ON r.agent=s.agent
         WHERE r.parked_ms IS NOT NULL AND s.state='leased' AND s.pooled=0
         ORDER BY r.parked_ms,s.id",
    )?;
    let ids = query
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    ids.iter().map(|sid| store::slot(db, sid)).collect()
}

pub fn reap(db: &Connection, startup: bool) -> Result<()> {
    let mut q = db.prepare(
        "SELECT s.id FROM retained r JOIN slots s ON s.agent=r.agent
         JOIN agents a ON a.id=r.agent
         WHERE (r.switching_ms IS NOT NULL AND (?1 OR r.switching_ms+15000<=?2))
           OR (r.parked_ms IS NOT NULL AND min(a.expires_ms,r.parked_ms+r.idle_s*1000)<=?2)",
    )?;
    let expired = q
        .query_map(params![startup, now_ms()], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for sid in expired {
        store::retire(db, &sid)?;
    }
    Ok(())
}

struct Retained {
    agent: String,
    handle: String,
    parked: Option<i64>,
    idle_s: i64,
    expires: i64,
    name: String,
    batch: String,
}

impl Retained {
    fn find(db: &Connection, group: &str, thread_key: &str) -> Result<Option<Self>> {
        let found = db
            .query_row(
                "SELECT r.agent,r.handle,r.parked_ms,r.idle_s,a.expires_ms,a.name,a.batch
             FROM retained r JOIN agents a ON a.id=r.agent WHERE r.gid=? AND r.thread_key=?",
                params![group, thread_key],
                |r| {
                    Ok(Self {
                        agent: r.get(0)?,
                        handle: r.get(1)?,
                        parked: r.get(2)?,
                        idle_s: r.get(3)?,
                        expires: r.get(4)?,
                        name: r.get(5)?,
                        batch: r.get(6)?,
                    })
                },
            )
            .optional()?;
        Ok(found)
    }

    fn checkout(
        self,
        db: &Connection,
        gid: &str,
        machine: &crate::catalog::Machine,
        key: &Key,
    ) -> Result<Response> {
        let parked = self
            .parked
            .ok_or_else(|| Error::new("Busy", "session already checked out"))?;
        ensure!(
            parked + self.idle_s * 1000 > now_ms() && self.expires > now_ms(),
            Error::new("SessionGone", "retention elapsed")
        );
        let slot = store::current(db, gid, &self.agent)?;
        ensure!(
            !slot.pooled && machine.accepts(&slot),
            Error::conflict("retained machine profile differs")
        );
        key.begin(db)?;
        db.execute(
            "UPDATE retained SET parked_ms=NULL WHERE agent=?",
            [&self.agent],
        )?;
        store::audit(
            db,
            "session_resume",
            json!({"group":gid,"agent":self.agent}),
        )?;
        let reply = Response::Ok(json!({
            "resumed":true,"idle_s":self.idle_s,
            "agents":[{"id":self.handle,"name":self.name,"batch":self.batch,"expires_ms":self.expires}]
        }));
        key.finish(db, &reply)?;
        Ok(reply)
    }
}

impl Runtime {
    pub async fn session_command(
        self: &Arc<Self>,
        who: &Identity,
        token: &str,
        command: &SessionCommand,
        request_id: &str,
    ) -> Result<Response> {
        validate::key(request_id)?;
        let owner = &who.principal;
        let gid = match command {
            SessionCommand::OpenSession { group, .. }
            | SessionCommand::DiscardParked { group, .. }
            | SessionCommand::ParkSession { group, .. } => group,
        };
        validate::handle(gid)?;
        let key = Key::group(owner, gid, request_id, command)?;
        match command {
            SessionCommand::DiscardParked {
                batch, generation, ..
            } => {
                validate::key(batch)?;
                ensure!(
                    generation.len() == 64 && generation.bytes().all(|c| c.is_ascii_hexdigit()),
                    Error::invalid("invalid park generation")
                );
                let response = self.db.local(&key, |db| {
                    store::group(db, owner, gid, true)?;
                    // Hold the same writer transaction as checkout. The generation
                    // changes on every park, even within the same physical lease.
                    let parked: Option<(String, String)> = db
                        .query_row(
                            "SELECT s.id,r.handle FROM retained r JOIN agents a ON a.id=r.agent
                            JOIN slots s ON s.agent=a.id WHERE r.gid=? AND a.batch=?
                            AND r.parked_ms IS NOT NULL AND s.state='leased' AND s.pooled=0",
                            params![gid, batch],
                            |row| Ok((row.get(0)?, row.get(1)?)),
                        )
                        .optional()?;
                    let Some((slot, _)) = parked.filter(|(_, h)| generation == &park_generation(h))
                    else {
                        return Ok(json!({"retiring":false}));
                    };
                    store::retire(db, &slot)?;
                    Ok(json!({"retiring":true}))
                })?;
                self.changed.notify_waiters();
                Ok(response)
            }
            SessionCommand::ParkSession { agent, .. } => self.park(owner, gid, agent, &key).await,
            SessionCommand::OpenSession {
                thread,
                profile,
                lease_s,
                idle_s,
                timeout_s,
                require_existing,
                ..
            } => {
                ensure!(
                    !thread.is_empty() && thread.len() <= 256 && !thread.contains('\0'),
                    Error::invalid("invalid thread")
                );
                ensure!(
                    (1..=3600).contains(lease_s)
                        && (1..=3600).contains(idle_s)
                        && (1..=300).contains(timeout_s),
                    Error::invalid("invalid session duration")
                );
                ensure!(
                    profile.reuse == Reuse::None
                        && profile.network == "none"
                        && profile.sharing == "exclusive",
                    Error::invalid("sessions need private offline leases")
                );
                validate::validate_profile(&self.cfg, who, profile, Warm::Prefer)?;
                let machine = self.cfg.catalog.select(profile)?;
                ensure!(
                    machine.image.tools.is_none(),
                    Error::invalid("interactive tools require a new lease")
                );
                let thread_key = hex::encode(Sha256::digest(thread.as_bytes()));
                let key = key.admission();
                let reply = self.db.write(|db| {
                    store::group(db, owner, gid, true)?;
                    self.cfg
                        .allow_policy(crate::resources::policy(db, gid)?, who)?;
                    if let Some(mut reply) = key.cached(db)? {
                        if let Response::Ok(v) = &mut reply
                            && v.get("resumed").is_none()
                        {
                            v["resumed"] = json!(false);
                            v["idle_s"] = json!(idle_s);
                        }
                        return Ok(Some(reply));
                    }
                    ensure!(
                        !self.cfg.storage_pressure()?,
                        Error::new("StoragePressure", "host storage below watermark")
                    );
                    if let Some(saved) = Retained::find(db, gid, &thread_key)? {
                        self.cfg.memory_headroom().admit()?;
                        return saved.checkout(db, gid, machine, &key).map(Some);
                    }
                    ensure!(
                        !require_existing,
                        Error::new("SessionGone", "retained VM is no longer available")
                    );
                    Ok(None)
                })?;
                if let Some(reply) = reply {
                    return Ok(reply);
                }
                let names = [format!("session-{thread_key}")];
                let mut response = self
                    .admit(Batch {
                        owner,
                        token,
                        group: gid,
                        key: &key,
                        names: &names,
                        machine,
                        pooled: false,
                        warm: Warm::Prefer,
                        lease_s: *lease_s,
                        timeout_s: *timeout_s,
                        shared: None,
                        retention: Some(Intent {
                            thread_key: &thread_key,
                            idle_s: *idle_s,
                        }),
                    })
                    .await?;
                if let Response::Ok(v) = &mut response {
                    v["resumed"] = json!(false);
                    v["idle_s"] = json!(idle_s);
                }
                Ok(response)
            }
        }
    }

    async fn park(&self, owner: &str, gid: &str, handle: &str, key: &Key) -> Result<Response> {
        validate::handle(handle)?;
        let start = self.db.write(|db| {
            store::group(db, owner, gid, true)?;
            if let Some(reply) = key.cached(db)? {
                return Ok(Err(reply));
            }
            let lease = resolve(db, gid, handle)?;
            let slot = store::current(db, gid, &lease)?;
            let writing: bool = db.query_row(
                "SELECT EXISTS(SELECT 1 FROM workspaces WHERE agent=?)",
                [&lease],
                |r| r.get(0),
            )?;
            ensure!(
                !writing,
                Error::new("Busy", "release the workspace writer first")
            );
            let changed = db.execute(
                "UPDATE retained SET switching_ms=? WHERE agent=? AND handle=?
                 AND parked_ms IS NULL AND switching_ms IS NULL",
                params![now_ms(), lease, handle],
            )?;
            ensure!(changed == 1 && !slot.pooled, Error::stale());
            key.begin(db)?;
            Ok(Ok((lease, slot)))
        })?;
        let (lease, slot) = match start {
            Ok(v) => v,
            Err(reply) => return Ok(reply),
        };
        let next = id();
        let status = self
            .cfg
            .rpc(
                &slot,
                Control::Rotate {
                    lease: lease.clone(),
                    previous: handle.to_owned(),
                    next: next.clone(),
                },
            )
            .await;
        let status = status.and_then(|s| {
            self.cfg
                .validate_status(&slot, &s, "leased", Some(&lease))?;
            Ok(s)
        });
        let response = self.db.write(|db| {
            let Some(current) = db
                .query_row(
                    "SELECT idle_s FROM retained WHERE agent=? AND switching_ms IS NOT NULL",
                    [&lease],
                    |r| r.get::<_, i64>(0),
                )
                .optional()?
            else {
                let stale = Response::Error(Error::stale());
                key.finish(db, &stale)?;
                return Ok(stale);
            };
            let response = match status {
                Ok(s) if s.handle.as_deref() == Some(&next) => {
                    let now = now_ms();
                    let until = store::expires(db, &lease)?.min(now + current * 1000);
                    db.execute(
                        "UPDATE retained SET handle=?,parked_ms=?,switching_ms=NULL WHERE agent=?",
                        params![next, now, lease],
                    )?;
                    store::audit(
                        db,
                        "session_park",
                        json!({"group":gid,"agent":lease,"until_ms":until}),
                    )?;
                    Response::Ok(
                        json!({"retained_until_ms":until,"generation":park_generation(&next)}),
                    )
                }
                Ok(s) if s.handle.as_deref().unwrap_or(&lease) == handle => {
                    db.execute(
                        "UPDATE retained SET switching_ms=NULL WHERE agent=?",
                        [&lease],
                    )?;
                    Response::Error(Error::new("Busy", "session has a live command"))
                }
                _ => {
                    store::retire(db, &slot.id)?;
                    Response::Error(Error::unknown())
                }
            };
            key.finish(db, &response)?;
            Ok(response)
        })?;
        self.changed.notify_waiters();
        Ok(response)
    }
}

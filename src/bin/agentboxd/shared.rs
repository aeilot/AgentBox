//! Explicit sharing within one Group and one issuing credential. A logical
//! member is never the physical charge identity or an independently pooled VM.
use crate::{
    admission::Batch,
    config::credential_id,
    now_ms,
    runtime::Runtime,
    shim::{Control, LANES, Member},
    store::{self, Key, Slot},
};
use agentbox::protocol::{Error, Response, id};
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};
use tokio::time::{sleep, timeout};

pub const ANCHOR: &str = ":shared";

pub fn internal(db: &Connection, gid: &str, handle: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM agents WHERE gid=? AND id=? AND name=':shared')",
        [gid, handle],
        |r| r.get(0),
    )?)
}

pub fn list(db: &Connection, gid: &str, out: &mut Vec<Value>) -> Result<()> {
    let mut q = db.prepare(
        "SELECT m.id,m.name,m.batch,a.expires_ms FROM shared_members m
         JOIN agents a ON a.id=m.lease AND a.gid=m.gid WHERE m.gid=? AND a.phase='leased'
         AND m.closing_ms IS NULL AND m.closed_ms IS NULL ORDER BY m.serial",
    )?;
    for r in q.query_map([gid], |r| {
        Ok(json!({
            "id":r.get::<_,String>(0)?,"name":r.get::<_,String>(1)?,"batch":r.get::<_,String>(2)?,
            "expires_ms":r.get::<_,i64>(3)?,"sharing":"shared","phase":"leased"
        }))
    })? {
        out.push(r?);
    }
    Ok(())
}

pub fn report(db: &Connection, gid: &str, batch: &str) -> Result<Option<Option<Value>>> {
    let (total, ended, terminal): (u32, u32, u32) = db.query_row(
        "SELECT count(*),count(closed_ms),coalesce(sum(terminal),0)
         FROM shared_members WHERE gid=? AND batch=?",
        [gid, batch],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    Ok((total > 0)
        .then(|| (ended == total).then(|| json!({"destroyed":terminal,"reset_verified":0}))))
}

pub struct Join<'a> {
    pub names: &'a [String],
    pub credential: [u8; 32],
}

impl Join<'_> {
    pub fn attach(
        &self,
        db: &Connection,
        gid: &str,
        batch: &str,
        lease: &str,
        expires: i64,
    ) -> Result<Vec<Value>> {
        store::check_names(db, gid, self.names)?;
        let mut occupied = [false; LANES];
        let mut q =
            db.prepare("SELECT lane FROM shared_members WHERE lease=? AND closed_ms IS NULL")?;
        for lane in q.query_map([lease], |r| r.get::<_, usize>(0))? {
            occupied[lane?] = true;
        }
        let free = occupied
            .iter()
            .enumerate()
            .filter_map(|(i, b)| (!b).then_some(i));
        ensure!(free.clone().count() >= self.names.len(), Error::capacity());
        let mut members = Vec::new();
        for (name, lane) in self.names.iter().zip(free) {
            let member = id();
            db.execute(
                "INSERT INTO shared_members(id,gid,lease,credential,name,batch,lane)
                 VALUES(?,?,?,?,?,?,?)",
                params![member, gid, lease, self.credential, name, batch, lane],
            )?;
            let serial = db.last_insert_rowid();
            store::audit(
                db,
                "member_join",
                json!({"group":gid,"agent":lease,
                "member":member,"batch":batch,"lane":lane,"serial":serial}),
            )?;
            members.push(json!({"id":member,"name":name,"batch":batch,"expires_ms":expires,"sharing":"shared"}));
        }
        Ok(members)
    }
}

pub enum Existing {
    Absent,
    Pending,
    Joined(Response),
}

/// Called under the allocator's transaction, including on each wakeup. Racing
/// first spawns will observe the same binding or join the committed lease.
pub fn existing(db: &Connection, b: &Batch<'_>, names: &[String]) -> Result<Existing> {
    store::group(db, b.owner, b.group, true)?;
    let existing = db
        .query_row(
            "SELECT id,phase FROM agents WHERE gid=? AND name=':shared'
         AND phase IN ('binding','leased','draining')",
            [b.group],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?;
    let Some((lease, phase)) = existing else {
        return Ok(Existing::Absent);
    };
    if phase != "leased" {
        return Ok(Existing::Pending);
    }
    let credential = credential_id(b.token)?;
    let allowed: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM shared_members WHERE lease=? AND credential=?
           AND closing_ms IS NULL AND closed_ms IS NULL)",
        params![lease, credential],
        |r| r.get(0),
    )?;
    ensure!(allowed, Error::denied());
    let slot = store::current(db, b.group, &lease)?;
    ensure!(
        !slot.pooled && b.machine.accepts(&slot),
        Error::conflict("shared machine profile differs")
    );
    let expires = store::expires(db, &lease)?;
    ensure!(
        expires <= now_ms() + i64::from(b.lease_s) * 1000,
        Error::conflict("shared cutoff exceeds requested lease")
    );
    let members = Join { names, credential }.attach(db, b.group, &b.key.id, &lease, expires)?;
    let reply = Response::Ok(json!({"agents":members}));
    b.key.finish(db, &reply)?;
    Ok(Existing::Joined(reply))
}

struct Participant {
    lease: String,
    member: Member,
    closing: bool,
    closed: bool,
}

fn find(db: &Connection, gid: &str, agent: &str, token: &str) -> Result<Option<Participant>> {
    let entry = db
        .query_row(
            "SELECT lease,lane,serial,closing_ms IS NOT NULL,closed_ms IS NOT NULL,credential=?
        FROM shared_members WHERE gid=? AND id=?",
            params![credential_id(token)?, gid, agent],
            |r| {
                Ok((
                    Participant {
                        lease: r.get(0)?,
                        member: Member {
                            lane: r.get(1)?,
                            serial: r.get(2)?,
                        },
                        closing: r.get(3)?,
                        closed: r.get(4)?,
                    },
                    r.get::<_, bool>(5)?,
                ))
            },
        )
        .optional()?;
    match entry {
        None => Ok(None),
        Some((participant, true)) => Ok(Some(participant)),
        Some((_, false)) => Err(Error::denied().into()),
    }
}

pub fn resolve(
    db: &Connection,
    gid: &str,
    handle: &str,
    token: &str,
) -> Result<(String, Option<Member>)> {
    if let Some(p) = find(db, gid, handle, token)? {
        ensure!(!p.closed && !p.closing, Error::stale());
        return Ok((p.lease, Some(p.member)));
    }
    Ok((crate::session::resolve(db, gid, handle)?, None))
}

enum Detach {
    Done(Response),
    Drain(Slot),
    Fence(Slot, Member),
    Wait,
}

fn begin_stop(
    db: &Connection,
    gid: &str,
    handle: &str,
    p: Participant,
    key: &Key,
) -> Result<Detach> {
    if let Some(reply) = key.resumable(db)? {
        return Ok(Detach::Done(reply));
    }
    if p.closed {
        return Ok(Detach::Wait);
    }
    let phase: String = db.query_row(
        "SELECT phase FROM agents WHERE gid=? AND id=?",
        [gid, &p.lease],
        |r| r.get(0),
    )?;
    if phase != "leased" {
        return Ok(Detach::Wait);
    }
    let slot = store::find_lease(db, gid, &p.lease)?;
    if !p.closing {
        db.execute(
            "UPDATE shared_members SET closing_ms=? WHERE id=?",
            params![now_ms(), handle],
        )?;
        store::audit(
            db,
            "member_fence",
            json!({"agent":p.lease,"group":gid,"member":handle}),
        )?;
    }
    let other: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM shared_members WHERE lease=?
        AND closing_ms IS NULL AND closed_ms IS NULL)",
        [&p.lease],
        |r| r.get(0),
    )?;
    if other {
        return Ok(Detach::Fence(slot, p.member));
    }
    store::draining(db, &slot)?;
    Ok(Detach::Drain(store::slot(db, &slot.id)?))
}

impl Runtime {
    async fn fence_member(&self, slot: &Slot, member: Member) -> Result<()> {
        let lease = slot.agent.clone().ok_or_else(Error::stale)?;
        loop {
            let status = self
                .cfg
                .rpc(
                    slot,
                    Control::CloseMember {
                        lease: lease.clone(),
                        member,
                    },
                )
                .await?;
            self.cfg
                .validate_status(slot, &status, "leased", Some(&lease))?;
            let answer = status.job.ok_or_else(Error::unknown)?.result()?;
            if answer["closed"] == true {
                return Ok(());
            }
            sleep(Duration::from_millis(25)).await;
        }
    }

    pub async fn stop_member(
        self: &Arc<Self>,
        owner: &str,
        gid: &str,
        handle: &str,
        token: &str,
        key: &Key,
    ) -> Result<Option<Response>> {
        let action = self.db.write(|db| {
            store::group(db, owner, gid, false)?;
            find(db, gid, handle, token)?
                .map(|p| begin_stop(db, gid, handle, p, key))
                .transpose()
        })?;
        match action {
            None => return Ok(None),
            Some(Detach::Done(reply)) => return Ok(Some(reply)),
            Some(Detach::Drain(slot)) => self.release(slot),
            Some(Detach::Wait) => (),
            Some(Detach::Fence(slot, member)) => {
                if matches!(
                    timeout(Duration::from_secs(9), self.fence_member(&slot, member)).await,
                    Ok(Ok(()))
                ) {
                    self.db.write(|db| {
                        if db.execute(
                            "UPDATE shared_members SET closed_ms=? WHERE id=? AND closed_ms IS NULL
                           AND lease IN (SELECT id FROM agents WHERE phase='leased')",
                            params![now_ms(), handle],
                        )? == 1
                        {
                            store::audit(
                                db,
                                "member_left",
                                json!({"agent":slot.agent,"member":handle,"group":gid}),
                            )?;
                        }
                        Ok(())
                    })?;
                } else {
                    // Never reuse a lane if the shim could still accept old descriptors.
                    self.retire_if_current(&slot, "member_fence_failed")?;
                }
                self.changed.notify_waiters();
            }
        }
        self.until(15, || {
            self.db.write(|db| {
                if let Some(reply) = key.resumable(db)? {
                    return Ok(Some(reply));
                }
                let closed: bool = db.query_row(
                    "SELECT closed_ms IS NOT NULL FROM shared_members WHERE id=?",
                    [handle],
                    |r| r.get(0),
                )?;
                if !closed {
                    return Ok(None);
                }
                let response = Response::Ok(json!({"stopped":true}));
                key.finish(db, &response)?;
                Ok(Some(response))
            })
        })
        .await
        .map(Some)
    }
}

/// An interrupted fence has no durable proof that the lane is empty.
pub fn reap(db: &Connection, startup: bool) -> Result<()> {
    let mut q=db.prepare("SELECT DISTINCT s.id FROM slots s JOIN shared_members m ON s.agent=m.lease
         WHERE s.state='leased' AND m.closed_ms IS NULL AND m.closing_ms IS NOT NULL AND (? OR m.closing_ms+15000<=?)")?;
    let rows = q
        .query_map(params![startup, now_ms()], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for sid in rows {
        store::retire(db, &sid)?;
    }
    Ok(())
}

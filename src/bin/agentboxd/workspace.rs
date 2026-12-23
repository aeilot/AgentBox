//! A Group owns one optional versioned project. No guest path or file content
//! is put in the host inventory. Chunks and the publication point share SQLite.
use crate::{
    config::Identity,
    runtime::Runtime,
    store::{self, Key},
    validate,
};
use agentbox::{
    protocol::{Error, GroupCommand, MAX_ARTIFACT, Response, WorkspaceAction as Action, id},
    tree,
};
use anyhow::{Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

pub(crate) mod archive;

pub fn totals(db: &Connection) -> Result<Value> {
    if db.query_row("PRAGMA user_version", [], |r| r.get::<_, u32>(0))? < 4 {
        return Ok(Value::Null);
    }
    let (published, staged, uploaded): (u64, u64, u64) = db.query_row(
        "SELECT coalesce(sum(bytes) FILTER(WHERE staged=0),0),
                coalesce(sum(bytes) FILTER(WHERE staged=1),0),
                coalesce(sum(received) FILTER(WHERE staged=1),0) FROM workspace_images",
        [],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    Ok(json!({"bytes":published,"staged_bytes":staged,"uploaded_bytes":uploaded}))
}

pub fn info(db: &Connection, gid: &str) -> Result<Value> {
    Ok(db
        .query_row(
            "SELECT w.version,w.agent IS NOT NULL,coalesce(p.bytes,0),p.sha256,
                coalesce(s.bytes,0),coalesce(s.received,0)
         FROM workspaces w LEFT JOIN workspace_images p ON p.gid=w.gid AND p.staged=0
         LEFT JOIN workspace_images s ON s.gid=w.gid AND s.staged=1 WHERE w.gid=?",
            [gid],
            |r| {
                Ok(
                    json!({"version": r.get::<_,u64>(0)?,"busy":r.get::<_,bool>(1)?,
            "bytes":r.get::<_,u64>(2)?,"sha256":r.get::<_,Option<String>>(3)?,
            "staged_bytes":r.get::<_,u64>(4)?,"uploaded_bytes":r.get::<_,u64>(5)?}),
                )
            },
        )
        .optional()?
        .unwrap_or_else(|| {
            json!({"version":0,"busy":false,"bytes":0,"sha256":null,
                                             "staged_bytes":0,"uploaded_bytes":0})
        }))
}

pub(crate) fn validate_project(data: &[u8], hash: &str) -> Result<()> {
    ensure!(
        hex::encode(Sha256::digest(data)) == hash,
        Error::invalid("workspace digest mismatch")
    );
    let records = tree::parse(data)?;
    ensure!(
        records[0].kind == tree::Kind::Directory,
        Error::invalid("expected a project directory")
    );
    Ok(())
}

fn capacity(db: &Connection, bytes: u64, budget: u64) -> Result<()> {
    let used: u64 = db.query_row(
        "SELECT coalesce(sum(bytes),0) FROM workspace_images",
        [],
        |r| r.get(0),
    )?;
    ensure!(
        bytes <= budget.saturating_sub(used),
        Error::new("StorageCapacityExceeded", "workspace budget exceeded")
    );
    Ok(())
}

fn image(db: &Connection, image: &str, expected: usize, digest: Option<&str>) -> Result<()> {
    let mut stmt =
        db.prepare("SELECT offset,body FROM workspace_chunks WHERE image=? ORDER BY offset")?;
    let mut rows = stmt.query([image])?;
    let mut data = Vec::with_capacity(expected);
    while let Some(row) = rows.next()? {
        let bytes = row.get_ref(1)?.as_blob()?;
        ensure!(
            row.get::<_, usize>(0)? == data.len() && data.len() + bytes.len() <= expected,
            "workspace chunk range mismatch"
        );
        data.extend_from_slice(bytes);
    }
    ensure!(data.len() == expected, "workspace byte count mismatch");
    if let Some(hash) = digest {
        validate_project(&data, hash)?;
    }
    Ok(())
}

pub fn verify(db: &Connection) -> Result<()> {
    let invalid: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM workspaces w
          LEFT JOIN groups g ON g.id=w.gid LEFT JOIN agents a ON a.id=w.agent
          WHERE g.state IS NULL OR g.state='deleted' OR
            (w.agent IS NOT NULL AND (a.gid IS NOT w.gid OR a.phase<>'leased')))
          OR EXISTS(SELECT 1 FROM workspace_images i LEFT JOIN workspaces w ON i.gid=w.gid
            WHERE w.gid IS NULL OR (i.staged=1 AND w.writer IS NULL))
          OR EXISTS(SELECT 1 FROM workspace_chunks c LEFT JOIN workspace_images i ON i.id=c.image
            WHERE i.id IS NULL)",
        [],
        |r| r.get(0),
    )?;
    ensure!(!invalid, "invalid workspace ownership");
    let mut stmt = db.prepare("SELECT id,staged,received,sha256 FROM workspace_images")?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let staged: bool = row.get(1)?;
        let hash: String = row.get(3)?;
        image(
            db,
            &row.get::<_, String>(0)?,
            row.get(2)?,
            (!staged).then_some(hash.as_str()),
        )?;
    }
    Ok(())
}

fn read(db: &Connection, gid: &str, version: u64, offset: u64) -> Result<Value> {
    ensure!(
        info(db, gid)?["version"] == version,
        Error::conflict("workspace version changed")
    );
    ensure!(
        offset < tree::MAX_TREE as u64,
        Error::invalid("invalid workspace offset")
    );
    let bytes: Vec<u8> = db
        .query_row(
            "SELECT c.body FROM workspace_images i JOIN workspace_chunks c ON c.image=i.id
         WHERE i.gid=? AND i.staged=0 AND c.offset=?",
            params![gid, offset],
            |r| r.get(0),
        )
        .optional()?
        .ok_or_else(Error::not_found)?;
    Ok(json!({"data":STANDARD.encode(bytes)}))
}

impl Runtime {
    pub fn group_command(
        &self,
        who: &Identity,
        command: &GroupCommand,
        key: &str,
    ) -> Result<Response> {
        let GroupCommand::Workspace { group: gid, action } = command;
        validate::handle(gid)?;
        let owner = &who.principal;
        if matches!(
            action,
            Action::Info | Action::Read { .. } | Action::Check { .. }
        ) {
            return self.db.read(|db| {
                store::group(db, owner, gid, true)?;
                let value = match action {
                    Action::Info => info(db, gid)?,
                    Action::Check { writer } => {
                        let agent: String = db
                            .query_row(
                                "SELECT agent FROM workspaces WHERE gid=? AND writer=?",
                                [gid, writer],
                                |r| r.get(0),
                            )
                            .optional()?
                            .ok_or_else(Error::stale)?;
                        store::current(db, gid, &agent)?;
                        info(db, gid)?
                    }
                    Action::Read { version, offset } => read(db, gid, *version, *offset)?,
                    _ => unreachable!(),
                };
                Ok(Response::Ok(value))
            });
        }
        validate::key(key)?;
        let key = Key::group(owner, gid, key, command)?;
        self.db.local(&key, |db| {
            store::group(db, owner, gid, true)?;
            if !matches!(
                action,
                Action::Clear { .. } | Action::Release { .. } | Action::Abort { .. }
            ) && self.cfg.storage_pressure()?
            {
                return Err(Error::new("StoragePressure", "host storage below watermark").into());
            }
            let authorize = |agent: &str| -> Result<()> {
                validate::handle(agent)?;
                let slot = store::current(db, gid, agent)?;
                self.cfg.catalog.authorize(&slot, who)?;
                if slot.pooled && (!who.allows(self.cfg.pool) || !self.cfg.pool_enabled()) {
                    return Err(Error::denied().into());
                }
                Ok(())
            };
            change(db, gid, action, self.cfg.workspace_budget_bytes, authorize)
        })
    }
}

fn change(
    db: &Connection,
    gid: &str,
    action: &Action,
    budget: u64,
    authorize: impl Fn(&str) -> Result<()>,
) -> Result<Value> {
    let current = info(db, gid)?;
    let check_writer = |writer: &str| -> Result<String> {
        validate::handle(writer)?;
        let agent: String = db
            .query_row(
                "SELECT agent FROM workspaces WHERE gid=? AND writer=?",
                [gid, writer],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(Error::stale)?;
        authorize(&agent)?;
        Ok(agent)
    };
    let conflict = || Error::conflict("workspace version or writer changed");
    match action {
        Action::Acquire { agent } => {
            let agent = crate::session::resolve(db, gid, agent)?;
            authorize(&agent)?;
            ensure!(
                current["busy"] == false,
                Error::new("Busy", "workspace already has a writer")
            );
            let writer = id();
            db.execute(
                "INSERT INTO workspaces(gid,agent,writer) VALUES(?,?,?)
                ON CONFLICT(gid) DO UPDATE SET agent=excluded.agent,writer=excluded.writer",
                params![gid, agent, writer],
            )?;
            Ok(json!({"writer":writer,"workspace": info(db,gid)?}))
        }
        Action::Release { writer } => {
            check_writer(writer)?;
            db.execute(
                "DELETE FROM workspace_images WHERE gid=? AND staged=1",
                [gid],
            )?;
            db.execute(
                "UPDATE workspaces SET agent=NULL,writer=NULL WHERE gid=?",
                [gid],
            )?;
            info(db, gid)
        }
        Action::Begin {
            writer,
            version,
            bytes,
            sha256,
        } => {
            check_writer(writer)?;
            ensure!(
                current["version"] == *version && current["staged_bytes"] == 0,
                conflict()
            );
            ensure!(
                (1..=tree::MAX_TREE as u64).contains(bytes)
                    && sha256.len() == 64
                    && sha256
                        .bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
                Error::invalid("invalid workspace size or digest")
            );
            capacity(db, *bytes, budget)?;
            let upload = id();
            db.execute(
                "INSERT INTO workspace_images(id,gid,staged,bytes,sha256) VALUES(?,?,1,?,?)",
                params![upload, gid, bytes, sha256],
            )?;
            Ok(json!({"upload":upload}))
        }
        Action::Append {
            writer,
            upload,
            offset,
            data,
        } => {
            check_writer(writer)?;
            validate::handle(upload)?;
            let block = STANDARD
                .decode(data)
                .map_err(|_| Error::invalid("invalid workspace chunk"))?;
            ensure!(
                *offset < tree::MAX_TREE as u64 && (1..=MAX_ARTIFACT).contains(&block.len()),
                Error::invalid("invalid workspace range")
            );
            let changed=db.execute(
                "UPDATE workspace_images SET received=received+?1 WHERE gid=?2 AND id=?3 AND staged=1
                   AND received=?4 AND min(bytes-received,?5)=?1",
                params![block.len(),gid,upload,offset,MAX_ARTIFACT])?;
            ensure!(
                changed == 1,
                Error::conflict("unexpected upload or chunk offset")
            );
            db.execute(
                "INSERT INTO workspace_chunks(image,offset,body) VALUES(?,?,?)",
                params![upload, offset, block],
            )?;
            Ok(json!({"received":*offset+block.len() as u64}))
        }
        Action::Abort { writer, upload } => {
            check_writer(writer)?;
            validate::handle(upload)?;
            ensure!(
                db.execute(
                    "DELETE FROM workspace_images WHERE gid=? AND staged=1 AND id=?",
                    [gid, upload]
                )? == 1,
                conflict()
            );
            info(db, gid)
        }
        Action::Commit { writer, upload } => {
            let agent = check_writer(writer)?;
            validate::handle(upload)?;
            let (size,hash):(usize,String)=db.query_row(
                "SELECT bytes,sha256 FROM workspace_images WHERE gid=? AND id=? AND staged=1 AND received=bytes",
                [gid,upload],|r|Ok((r.get(0)?,r.get(1)?))).optional()?.ok_or_else(conflict)?;
            image(db, upload, size, Some(&hash))?;
            authorize(&agent)?;
            db.execute(
                "DELETE FROM workspace_images WHERE gid=? AND staged=0",
                [gid],
            )?;
            db.execute(
                "UPDATE workspace_images SET staged=0 WHERE gid=? AND id=?",
                [gid, upload],
            )?;
            advance(db, gid, Some(agent))
        }
        Action::Clear { version } => {
            ensure!(
                current["version"] == *version && current["busy"] == false,
                conflict()
            );
            if current["bytes"] == 0 {
                return Ok(current);
            }
            db.execute("DELETE FROM workspace_images WHERE gid=?", [gid])?;
            advance(db, gid, None)
        }
        Action::Info | Action::Read { .. } | Action::Check { .. } => unreachable!(),
    }
}

fn advance(db: &Connection, gid: &str, agent: Option<String>) -> Result<Value> {
    db.execute("UPDATE workspaces SET version=version+1 WHERE gid=?", [gid])?;
    let current = info(db, gid)?;
    store::audit(
        db,
        "workspace",
        json!({"group":gid,"agent":agent,"version":current["version"],"bytes":current["bytes"],"sha256":current["sha256"]}),
    )?;
    Ok(current)
}

//! A Group owns each volume. Forks copy only a manifest. The first write
//! allocates changed blocks within the same Group and commits a new version.
//! No path supplied by a tenant is resolved in the host filesystem.
use crate::{
    config::{self, Identity},
    runtime::Runtime,
    session,
    store::{self, Key},
    validate, workspace,
};
use agentbox::{
    protocol::{Error, Response, VolumeAction as Action, VolumeCommand, id},
    tree,
};
use anyhow::{Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{Connection, OptionalExtension, Row, params};
use serde::Serialize;
use serde_json::{Value, json};

use tokio::net::UnixStream;

mod blocks;

pub const MAX_VOLUMES: usize = 16;

#[derive(Serialize)]
struct Head {
    id: String,
    name: String,
    version: u64,
    sealed: bool,
    bytes: usize,
    sha256: Option<String>,
}

impl Head {
    fn read(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            id: r.get("id")?,
            name: r.get("name")?,
            version: r.get("version")?,
            sealed: r.get("sealed")?,
            bytes: r.get("bytes")?,
            sha256: r.get("sha256")?,
        })
    }

    fn get(db: &Connection, gid: &str, volume: &str) -> Result<Self> {
        validate::handle(volume)?;
        Ok(db
            .query_row(
                "SELECT * FROM volumes WHERE gid=? AND id=?",
                params![gid, volume],
                Self::read,
            )
            .optional()?
            .ok_or_else(Error::not_found)?)
    }

    fn at(db: &Connection, gid: &str, volume: &str, version: u64) -> Result<Self> {
        let h = Self::get(db, gid, volume)?;
        ensure!(
            h.version == version,
            Error::conflict("volume version changed")
        );
        Ok(h)
    }

    fn record(
        &self,
        db: &Connection,
        gid: &str,
        event: &str,
        source: Option<&Self>,
    ) -> Result<Value> {
        let mut data = json!({"group":gid,"volume":self.id,"version":self.version,
            "bytes":self.bytes,"sha256":self.sha256,"sealed":self.sealed});
        if let Some(parent) = source {
            data["source"] = json!(parent.id);
            data["source_version"] = json!(parent.version);
        }
        store::audit(db, event, data)?;
        Ok(json!(self))
    }
}

fn create(
    db: &Connection,
    gid: &str,
    name: &str,
    source: Option<&Head>,
    sealed: bool,
) -> Result<Value> {
    validate::label(name)?;
    ensure!(
        !matches!(name, "." | ".."),
        Error::invalid("invalid volume name")
    );
    let count: usize = db.query_row("SELECT count(*) FROM volumes WHERE gid=?", [gid], |r| {
        r.get(0)
    })?;
    ensure!(count < MAX_VOLUMES, Error::capacity());
    let volume = id();
    let changed = db.execute(
        "INSERT INTO volumes(id,gid,name) VALUES(?,?,?) ON CONFLICT(gid,name) DO NOTHING",
        params![volume, gid, name],
    )?;
    ensure!(changed == 1, Error::conflict("volume name in use"));
    if let Some(original) = source {
        ensure!(
            original.bytes > 0,
            Error::conflict("publish a volume before forking")
        );
        db.execute(
            "UPDATE volumes SET version=1,bytes=?,sha256=?,sealed=? WHERE gid=? AND id=?",
            params![original.bytes, original.sha256, sealed, gid, volume],
        )?;
        db.execute(
            "INSERT INTO volume_chunks(gid,volume,offset,hash)
            SELECT gid,?,offset,hash FROM volume_chunks WHERE gid=? AND volume=?",
            params![volume, gid, original.id],
        )?;
    }
    let event = if source.is_some() {
        "volume_fork"
    } else {
        "volume_create"
    };
    Head::get(db, gid, &volume)?.record(db, gid, event, source)
}

pub fn usage(db: &Connection, gid: &str) -> Result<Value> {
    Ok(db.query_row(
        "SELECT count(*), coalesce(sum(bytes),0),
        (SELECT coalesce(sum(length(body)),0) FROM volume_blocks WHERE gid=?1)
        FROM volumes WHERE gid=?1",
        [gid],
        |r| {
            Ok(
                json!({"count":r.get::<_,usize>(0)?,"logical_bytes":r.get::<_,u64>(1)?,
                "stored_bytes":r.get::<_,u64>(2)?}),
            )
        },
    )?)
}

pub fn totals(db: &Connection) -> Result<Value> {
    if db.query_row("PRAGMA user_version", [], |r| r.get::<_, u32>(0))? < 7 {
        return Ok(Value::Null);
    }
    Ok(db.query_row(
        "SELECT count(*), coalesce(sum(bytes),0),(SELECT bytes FROM volume_usage WHERE singleton=1)
        FROM volumes",
        [],
        |r| {
            Ok(
                json!({"count":r.get::<_,u64>(0)?,"logical_bytes":r.get::<_,u64>(1)?,
             "stored_bytes":r.get::<_,u64>(2)?}),
            )
        },
    )?)
}

pub fn verify(db: &Connection) -> Result<()> {
    blocks::verify(db)
}

impl Runtime {
    fn writable_volume(
        &self,
        db: &Connection,
        who: &Identity,
        gid: &str,
        action: &Action,
    ) -> Result<()> {
        let Action::Publish {
            volume,
            version,
            agent,
            ..
        } = action
        else {
            unreachable!()
        };
        store::group(db, &who.principal, gid, true)?;
        let head = Head::at(db, gid, volume, *version)?;
        ensure!(!head.sealed, Error::conflict("volume is sealed"));
        ensure!(*version < i64::MAX as u64, Error::capacity());
        if let Some(handle) = agent {
            validate::handle(handle)?;
            let agent = session::resolve(db, gid, handle)?;
            let slot = store::current(db, gid, &agent)?;
            self.cfg.catalog.authorize(&slot, who)?;
            ensure!(
                !slot.pooled || (who.allows(self.cfg.pool) && self.cfg.pool_enabled()),
                Error::denied()
            );
        }
        self.check_archive_space()
    }

    pub async fn volume_command(
        &self,
        who: &Identity,
        token: &str,
        command: &VolumeCommand,
        request_id: &str,
        socket: &mut UnixStream,
    ) -> Result<Response> {
        let VolumeCommand::Volume { group: gid, action } = command;
        let owner = &who.principal;
        validate::handle(gid)?;
        if matches!(
            action,
            Action::List | Action::Info { .. } | Action::Read { .. }
        ) {
            return self.db.read(|db| {
                store::group(db, owner, gid, true)?;
                let value = match action {
                    Action::List => {
                        let mut query =
                            db.prepare("SELECT * FROM volumes WHERE gid=? ORDER BY name")?;
                        let list = query
                            .query_map([gid], Head::read)?
                            .collect::<rusqlite::Result<Vec<_>>>()?;
                        json!({"volumes":list})
                    }
                    Action::Info { volume } => json!(Head::get(db, gid, volume)?),
                    Action::Read {
                        volume,
                        version,
                        offset,
                    } => {
                        let head = Head::at(db, gid, volume, *version)?;
                        json!({"data":STANDARD.encode(blocks::read(db,gid,&head,*offset)?)})
                    }
                    _ => unreachable!(),
                };
                Ok(Response::Ok(value))
            });
        }
        validate::key(request_id)?;
        let key = Key::group(owner, gid, request_id, command)?;
        if let Action::Publish {
            volume,
            bytes,
            sha256,
            ..
        } = action
        {
            ensure!(
                (1..=tree::MAX_TREE).contains(bytes)
                    && sha256.len() == 64
                    && sha256
                        .bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
                Error::invalid("invalid volume archive")
            );
            let cached = self.db.read(|db| {
                if let Some(previous) = key.cached(db)? {
                    return Ok(Some(previous));
                }
                self.writable_volume(db, who, gid, action)?;
                Ok(None)
            })?;
            if let Some(reply) = cached {
                return Ok(reply);
            }
            let _permit = self.imports.try_acquire().map_err(|_| Error::capacity())?;
            let data = workspace::archive::receive_project(socket, *bytes, sha256).await?;
            let prepared = tokio::task::spawn_blocking(move || blocks::Upload::new(data)).await?;
            let current = config::authenticate(&self.cfg.state, token)?;
            ensure!(current.principal == *owner, Error::denied());
            return self.db.local(&key, |db| {
                self.writable_volume(db, &current, gid, action)?;
                prepared.commit(db, gid, volume, sha256, self.cfg.volume_budget_bytes)
            });
        }
        self.db.local(&key, |db| {
            store::group(db, owner, gid, true)?;
            if !matches!(action, Action::Delete { .. }) {
                self.check_archive_space()?;
            }
            match action {
                Action::Create { name } => create(db, gid, name, None, false),
                Action::Fork {
                    volume,
                    version,
                    name,
                    sealed,
                } => {
                    let parent = Head::at(db, gid, volume, *version)?;
                    create(db, gid, name, Some(&parent), *sealed)
                }
                Action::Delete { volume, version } => {
                    let old = Head::at(db, gid, volume, *version)?;
                    db.execute(
                        "DELETE FROM volumes WHERE gid=? AND id=?",
                        params![gid, volume],
                    )?;
                    blocks::collect(db, gid)?;
                    old.record(db, gid, "volume_delete", None)
                }
                _ => unreachable!(),
            }
        })
    }
}

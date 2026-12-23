//! Offline Group migration. Authorize before allocating a body, then check
//! again at the publication point. A partial transfer owns no durable state.
use super::{capacity, image, info, validate_project};
use crate::{
    config::{self, Identity},
    runtime::Runtime,
    store::{self, Key},
    validate,
};
use agentbox::{
    protocol::{ArchiveCommand, Error, MAX_ARTIFACT, Response, id, send},
    tree,
};
use anyhow::{Result, ensure};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use std::time::Duration;
use tokio::{io::AsyncReadExt, net::UnixStream, time::timeout};

fn available(db: &Connection, owner: &str, group: &str, version: u64) -> Result<()> {
    store::group(db, owner, group, true)?;
    let current = info(db, group)?;
    ensure!(
        current["busy"] == false,
        Error::new("Busy", "workspace has a writer")
    );
    ensure!(
        current["version"] == version,
        Error::conflict("workspace version changed")
    );
    Ok(())
}

// Reserve for both copies until the atomic replacement, like an ordinary save.
fn replace(db: &Connection, group: &str, size: usize, sha256: &str, budget: u64) -> Result<String> {
    capacity(db, size as u64, budget)?;
    db.execute(
        "INSERT INTO workspaces(gid) VALUES(?) ON CONFLICT(gid) DO NOTHING",
        [group],
    )?;
    db.execute(
        "DELETE FROM workspace_images WHERE gid=? AND staged=0",
        [group],
    )?;
    let new = id();
    db.execute("INSERT INTO workspace_images(id,gid,staged,bytes,sha256,received) VALUES(?1,?2,0,?3,?4,?3)",
        params![new,group,size,sha256])?;
    Ok(new)
}

fn publish(db: &Connection, group: &str, source: Option<(&str, u64)>) -> Result<Value> {
    db.execute(
        "UPDATE workspaces SET version=version+1 WHERE gid=?",
        [group],
    )?;
    let current = info(db, group)?;
    let mut event = json!({"group":group,"version":current["version"],"bytes":current["bytes"],"sha256":current["sha256"]});
    if let Some((gid, version)) = source {
        event["source"] = json!(gid);
        event["source_version"] = json!(version);
    }
    store::audit(
        db,
        if source.is_some() {
            "workspace_clone"
        } else {
            "workspace_import"
        },
        event,
    )?;
    Ok(current)
}

/// Called only after validation, authorization and acquiring a bounded import permit.
pub(crate) async fn receive_project(
    socket: &mut UnixStream,
    bytes: usize,
    sha256: &str,
) -> Result<Vec<u8>> {
    ensure!(
        (1..=tree::MAX_TREE).contains(&bytes),
        Error::invalid("invalid archive size")
    );
    let mut data = vec![0; bytes];
    timeout(Duration::from_secs(30), async {
        send(socket, &Response::Ok(json!({"ready":bytes}))).await?;
        socket
            .read_exact(&mut data)
            .await
            .map_err(|_| Error::invalid("short archive"))?;
        ensure!(
            socket.read(&mut [0u8; 1]).await? == 0,
            Error::invalid("unexpected archive suffix")
        );
        Ok::<_, anyhow::Error>(())
    })
    .await
    .map_err(|_| Error::invalid("archive transfer timeout"))??;
    let digest = sha256.to_owned();
    let data = tokio::task::spawn_blocking(move || {
        validate_project(&data, &digest)?;
        Ok::<_, anyhow::Error>(data)
    })
    .await??;
    Ok(data)
}

impl Runtime {
    pub(crate) fn check_archive_space(&self) -> Result<()> {
        ensure!(
            !self.cfg.storage_pressure()?,
            Error::new("StoragePressure", "host storage below watermark")
        );
        Ok(())
    }

    pub async fn archive(
        &self,
        who: &Identity,
        token: &str,
        command: &ArchiveCommand,
        request_id: &str,
        socket: &mut UnixStream,
    ) -> Result<Response> {
        use ArchiveCommand::*;
        let (group, sha256) = match command {
            ImportWorkspace { group, sha256, .. } | CloneWorkspace { group, sha256, .. } => {
                (group, sha256)
            }
        };
        validate::handle(group)?;
        validate::key(request_id)?;
        ensure!(
            sha256.len() == 64
                && sha256
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
            Error::invalid("invalid archive digest")
        );
        let owner = &who.principal;
        let key = Key::group(owner, group, request_id, command)?;
        let budget = self.cfg.workspace_budget_bytes;
        match command {
            CloneWorkspace {
                source,
                source_version,
                ..
            } => {
                validate::handle(source)?;
                ensure!(source != group, Error::invalid("distinct Groups required"));
                self.db.local(&key, |db| {
                    store::group(db, owner, source, true)?;
                    available(db, owner, group, 0)?;
                    self.check_archive_space()?;
                    let from = info(db, source)?;
                    ensure!(
                        from["version"] == *source_version && from["sha256"] == *sha256,
                        Error::conflict("source workspace changed")
                    );
                    let (old, size): (String, usize) = db.query_row(
                        "SELECT id,bytes FROM workspace_images WHERE gid=? AND staged=0",
                        [source],
                        |r| Ok((r.get(0)?, r.get(1)?)),
                    )?;
                    image(db, &old, size, Some(sha256))?;
                    let new = replace(db, group, size, sha256, budget)?;
                    db.execute(
                        "INSERT INTO workspace_chunks(image,offset,body)
                        SELECT ?,offset,body FROM workspace_chunks WHERE image=?",
                        params![new, old],
                    )?;
                    publish(db, group, Some((source, *source_version)))
                })
            }
            ImportWorkspace { version, bytes, .. } => {
                ensure!(
                    (1..=tree::MAX_TREE).contains(bytes),
                    Error::invalid("invalid archive size")
                );
                let cached = self.db.read(|db| {
                    if let Some(reply) = key.cached(db)? {
                        return Ok(Some(reply));
                    }
                    available(db, owner, group, *version)?;
                    capacity(db, *bytes as u64, budget)?;
                    Ok(None)
                })?;
                if let Some(reply) = cached {
                    return Ok(reply);
                }
                self.check_archive_space()?;
                let _permit = self.imports.try_acquire().map_err(|_| Error::capacity())?;
                let data = receive_project(socket, *bytes, sha256).await?;
                ensure!(
                    config::authenticate(&self.cfg.state, token)?.principal == *owner,
                    Error::denied()
                );
                self.db.local(&key, |db| {
                    available(db, owner, group, *version)?;
                    self.check_archive_space()?;
                    let new = replace(db, group, *bytes, sha256, budget)?;
                    {
                        let mut statement = db.prepare(
                            "INSERT INTO workspace_chunks(image,offset,body) VALUES(?,?,?)",
                        )?;
                        for (i, chunk) in data.chunks(MAX_ARTIFACT).enumerate() {
                            statement.execute(params![new, i * MAX_ARTIFACT, chunk])?;
                        }
                    }
                    publish(db, group, None)
                })
            }
        }
    }
}

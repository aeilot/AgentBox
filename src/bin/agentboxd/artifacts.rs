//! Object operations run inside the caller's authorized Group transaction.
//! Payload accounting excludes SQLite overhead, which the disk watermark covers.
use agentbox::protocol::{Error, MAX_ARTIFACT};
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};

pub const GROUP_BYTES: u64 = 8 * 1024 * 1024;
pub const GROUP_OBJECTS: u64 = 512;

fn measured(db: &Connection) -> Result<u64> {
    Ok(db.query_row(
        "SELECT coalesce(sum(length(body)),0) FROM artifacts",
        [],
        |r| r.get(0),
    )?)
}

pub fn total(db: &Connection) -> Result<u64> {
    Ok(db.query_row(
        "SELECT bytes FROM artifact_usage WHERE singleton=1",
        [],
        |r| r.get(0),
    )?)
}

pub fn check_total(db: &Connection) -> Result<u64> {
    let used = measured(db)?;
    ensure!(used == total(db)?, "artifact accounting mismatch");
    Ok(used)
}

pub fn usage(db: &Connection, gid: &str) -> Result<(u64, u64)> {
    Ok(db.query_row(
        "SELECT count(*), coalesce(sum(length(body)),0) FROM artifacts WHERE gid=?",
        [gid],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?)
}

pub fn get(db: &Connection, gid: &str, name: &str) -> Result<Vec<u8>> {
    db.query_row(
        "SELECT body FROM artifacts WHERE gid=? AND name=?",
        params![gid, name],
        |r| r.get(0),
    )
    .optional()?
    .ok_or_else(|| Error::not_found().into())
}

pub fn list(db: &Connection, gid: &str) -> Result<Value> {
    // 512 entries with 96-byte labels fit in one bounded control frame.
    let mut stmt =
        db.prepare("SELECT name,length(body) FROM artifacts WHERE gid=? ORDER BY name")?;
    let items = stmt
        .query_map([gid], |r| {
            Ok(json!({"key":r.get::<_,String>(0)?, "bytes":r.get::<_,u64>(1)?}))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(json!({"artifacts":items}))
}

pub fn put(db: &Connection, gid: &str, name: &str, body: &[u8], budget: u64) -> Result<Value> {
    if body.len() > MAX_ARTIFACT {
        return Err(Error::invalid("artifact too large").into());
    }
    let old: Option<u64> = db
        .query_row(
            "SELECT length(body) FROM artifacts WHERE gid=? AND name=?",
            params![gid, name],
            |r| r.get(0),
        )
        .optional()?;
    let (count, used) = usage(db, gid)?;
    let size = body.len() as u64;
    let previous = old.unwrap_or_default();
    if (old.is_none() && count >= GROUP_OBJECTS) || used - previous + size > GROUP_BYTES {
        return Err(Error::capacity().into());
    }
    // After a budget reduction, allow non-growing replacements and deletion.
    if size > previous && size - previous > budget.saturating_sub(total(db)?) {
        return Err(Error::new("StorageCapacityExceeded", "host artifact budget exceeded").into());
    }
    db.execute(
        "INSERT INTO artifacts(gid,name,body) VALUES(?,?,?)
         ON CONFLICT(gid,name) DO UPDATE SET body=excluded.body",
        params![gid, name, body],
    )?;
    Ok(json!({"bytes":size}))
}

pub fn remove(db: &Connection, gid: &str, name: &str) -> Result<Value> {
    let removed = db.execute(
        "DELETE FROM artifacts WHERE gid=? AND name=?",
        params![gid, name],
    )?;
    Ok(json!({"removed":removed == 1}))
}

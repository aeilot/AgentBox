//! Block identities are scoped by Group in every lookup and foreign key.
use super::Head;
use crate::workspace;
use agentbox::protocol::{Error, MAX_ARTIFACT};
use anyhow::{Result, ensure};
use rusqlite::{Connection, params};
use serde_json::Value;
use sha2::{Digest, Sha256};

fn hash(block: &[u8]) -> String {
    hex::encode(Sha256::digest(block))
}

pub struct Upload {
    data: Vec<u8>,
    hashes: Vec<String>,
}

impl Upload {
    pub fn new(data: Vec<u8>) -> Self {
        let hashes = data.chunks(MAX_ARTIFACT).map(hash).collect();
        Self { data, hashes }
    }

    pub fn commit(
        &self,
        db: &Connection,
        gid: &str,
        volume: &str,
        digest: &str,
        budget: u64,
    ) -> Result<Value> {
        let used: u64 = db.query_row(
            "SELECT bytes FROM volume_usage WHERE singleton=1",
            [],
            |r| r.get(0),
        )?;
        let mut added = 0;
        let mut put = db.prepare(
            "INSERT INTO volume_blocks(gid,hash,body) VALUES(?,?,?)
             ON CONFLICT(gid,hash) DO NOTHING",
        )?;
        // Charge the old version and all distinct new pages until commit.
        for (block, key) in self.data.chunks(MAX_ARTIFACT).zip(&self.hashes) {
            if put.execute(params![gid, key, block])? == 1 {
                added += block.len() as u64;
                ensure!(
                    added <= budget.saturating_sub(used),
                    Error::new("StorageCapacityExceeded", "volume block budget exceeded")
                );
            } else {
                let matches: bool = db.query_row(
                    "SELECT body=? FROM volume_blocks WHERE gid=? AND hash=?",
                    params![block, gid, key],
                    |r| r.get(0),
                )?;
                ensure!(matches, "inconsistent stored volume block");
            }
        }
        db.execute(
            "DELETE FROM volume_chunks WHERE gid=? AND volume=?",
            params![gid, volume],
        )?;
        let mut link =
            db.prepare("INSERT INTO volume_chunks(gid,volume,offset,hash) VALUES(?,?,?,?)")?;
        for (i, key) in self.hashes.iter().enumerate() {
            link.execute(params![gid, volume, i * MAX_ARTIFACT, key])?;
        }
        db.execute(
            "UPDATE volumes SET version=version+1,bytes=?,sha256=? WHERE gid=? AND id=?",
            params![self.data.len(), digest, gid, volume],
        )?;
        collect(db, gid)?;
        Head::get(db, gid, volume)?.record(db, gid, "volume_publish", None)
    }
}

pub fn collect(db: &Connection, gid: &str) -> Result<()> {
    db.execute(
        "DELETE FROM volume_blocks AS b WHERE b.gid=? AND NOT EXISTS (
        SELECT 1 FROM volume_chunks c WHERE c.gid=b.gid AND c.hash=b.hash)",
        [gid],
    )?;
    Ok(())
}

pub fn read(db: &Connection, gid: &str, head: &Head, offset: usize) -> Result<Vec<u8>> {
    ensure!(
        offset < head.bytes && offset.is_multiple_of(MAX_ARTIFACT),
        Error::invalid("invalid volume offset")
    );
    let (expected, body): (String, Vec<u8>) = db.query_row(
        "SELECT c.hash,b.body FROM volume_chunks c JOIN volume_blocks b
        ON b.gid=c.gid AND b.hash=c.hash WHERE c.gid=? AND c.volume=? AND c.offset=?",
        params![gid, head.id, offset],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    ensure!(
        body.len() == (head.bytes - offset).min(MAX_ARTIFACT) && hash(&body) == expected,
        "damaged volume block"
    );
    Ok(body)
}

pub fn verify(db: &Connection) -> Result<()> {
    let sound:bool=db.query_row(
        "SELECT (SELECT bytes FROM volume_usage WHERE singleton=1)=(SELECT coalesce(sum(length(body)),0) FROM volume_blocks)
            AND NOT EXISTS(SELECT 1 FROM volume_blocks b WHERE NOT EXISTS(
             SELECT 1 FROM volume_chunks c WHERE c.gid=b.gid AND c.hash=b.hash))
            AND NOT EXISTS(SELECT 1 FROM volumes v LEFT JOIN groups g ON g.id=v.gid
             WHERE g.id IS NULL OR g.state='deleted')
            AND NOT EXISTS(SELECT 1 FROM volume_chunks c LEFT JOIN volumes v ON c.volume=v.id
             WHERE c.gid IS NOT v.gid OR c.offset>=v.bytes)",
        [],|r|r.get(0))?;
    ensure!(sound, "invalid volume ownership or accounting");
    let mut query = db.prepare("SELECT * FROM volumes")?;
    let mut rows = query.query([])?;
    while let Some(row) = rows.next()? {
        let head = Head::read(row)?;
        if let Some(digest) = head.sha256.as_deref() {
            let gid: String = row.get("gid")?;
            let mut data = Vec::with_capacity(head.bytes);
            while data.len() < head.bytes {
                data.extend_from_slice(&read(db, &gid, &head, data.len())?);
            }
            workspace::validate_project(&data, digest)?;
        }
    }
    Ok(())
}

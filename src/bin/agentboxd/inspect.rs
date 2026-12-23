//! Read-only consistency checks over one SQLite snapshot. Host operator only.
use crate::now_ms;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value, json};
use std::{collections::BTreeMap, path::Path};

fn count(conn: &Connection, sql: &str) -> Result<u64> {
    Ok(conn.query_row(sql, [], |row| row.get::<_, u64>(0))?)
}

pub fn inspect(state: &Path) -> Result<Value> {
    let conn = Connection::open_with_flags(
        state.join("ledger.sqlite"),
        OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?;
    conn.execute_batch("BEGIN; PRAGMA trusted_schema=OFF;")?;
    let check = conn.query_row("PRAGMA quick_check", [], |row| row.get::<_, String>(0))?;
    ensure!(check == "ok", "SQLite consistency check failed");
    ensure!(
        count(&conn, "SELECT count(*) FROM pragma_foreign_key_check")? == 0,
        "dangling references"
    );
    ensure!(count(&conn,"SELECT count(*) FROM slots s LEFT JOIN agents a ON s.agent=a.id
        WHERE (s.charged_to IS NOT NULL AND (a.gid<>s.charged_to OR a.phase NOT IN ('binding','leased','draining')))
           OR (s.state='ready' AND (s.proof IS NULL OR json_extract(s.proof,'$.generation') IS NOT s.generation))
           OR (s.state='resetting' AND (s.charged_to IS NOT NULL OR a.phase IS NOT 'resetting'))
           OR (s.state IN ('binding','leased','draining') AND a.phase IS NOT s.state)")?==0,
        "inconsistent lease owner or phase");
    ensure!(
        count(
            &conn,
            "SELECT count(*) FROM agents a LEFT JOIN slots s ON s.agent=a.id
        WHERE (a.phase IN ('binding','leased','draining','resetting'))<>(s.id IS NOT NULL)"
        )? == 0,
        "lease without reservation or reservation after final receipt"
    );
    ensure!(
        count(
            &conn,
            "SELECT count(*) FROM (
        SELECT g.id FROM groups g JOIN slots s ON g.id=s.charged_to GROUP BY g.id
        HAVING count(*)>g.cpu OR SUM(s.reserved_mib)>g.memory_mib OR g.state='deleted')"
        )? == 0,
        "group exceeds its budget"
    );
    let mut by_state = BTreeMap::new();
    let mut summary = conn.prepare(
        "SELECT state,count(*),sum(reserved_mib),
        sum(iif(charged_to IS NULL,0,reserved_mib)) FROM slots GROUP BY state",
    )?;
    let mut rows = summary.query([])?;
    let (mut total, mut charged, mut slots) = (0, 0, 0);
    while let Some(row) = rows.next()? {
        let state: String = row.get(0)?;
        let n: u64 = row.get(1)?;
        let mib: u64 = row.get(2)?;
        let group_mib: u64 = row.get(3)?;
        by_state.insert(
            state,
            json!({"count":n,"reserved_mib":mib,"group_mib":group_mib}),
        );
        total += mib;
        charged += group_mib;
        slots += n;
    }
    let retired = count(&conn, "SELECT count(*) FROM audit WHERE kind='destroyed'")?;
    let created = count(&conn, "SELECT count(*) FROM audit WHERE kind='reserve'")?;
    ensure!(
        created == slots + retired && charged <= total,
        "reservation imbalance"
    );
    let pool_cpu = count(
        &conn,
        "SELECT coalesce(sum(json_extract(details,'$.cpu_us')),0) FROM audit WHERE kind='pool_cpu'",
    )?;
    let group_cpu = count(&conn, "SELECT coalesce(sum(cpu_us),0) FROM groups")?;
    let missing = count(
        &conn,
        "SELECT count(*) FROM audit WHERE kind IN ('pool_cpu','revoked') AND json_extract(details,'$.cpu_us') IS NULL",
    )?;
    let resets = count(&conn, "SELECT count(*) FROM audit WHERE kind='reset_ok'")?;
    Ok(
        json!({"checked_ms":now_ms(),"ledger":"ok","slots":slots,"states":by_state,
        "reserved_mib":total,"groups_mib":charged,"pool_mib":total-charged,
        "created":created,"destroyed":retired,"reset_verified":resets,
        "settled_cpu_us":{"pool":pool_cpu,"groups":group_cpu,"unknown_intervals":missing}}),
    )
}

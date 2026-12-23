//! Read-only consistency checks over one SQLite snapshot. Host operator only.
use crate::now_ms;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value, json};
use std::{collections::BTreeMap, fs, path::Path};

fn count(conn: &Connection, sql: &str) -> Result<u64> {
    Ok(conn.query_row(sql, [], |row| row.get::<_, u64>(0))?)
}

fn ledger_bytes(state: &Path) -> Result<u64> {
    let mut total = 0;
    for name in ["ledger.sqlite", "ledger.sqlite-wal", "ledger.sqlite-shm"] {
        match fs::metadata(state.join(name)) {
            Ok(file) => total += file.len(),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound && name != "ledger.sqlite" => (),
            Err(err) => return Err(err.into()),
        }
    }
    Ok(total)
}

pub fn reset_blocked(state: &Path) -> Result<bool> {
    let path = state.join("ledger.sqlite");
    if !path.try_exists()? {
        return Ok(false);
    }
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    db.execute_batch("PRAGMA trusted_schema=OFF;")?;
    Ok(crate::store::pool_gate(&db)?.blocked)
}

/// Fast operator snapshot. Reading the ledger cannot prove a live daemon or
/// guest is responsive. Report the lock, never advertise admission readiness.
pub fn pool_status(state: &Path) -> Result<Value> {
    let conn = Connection::open_with_flags(
        state.join("ledger.sqlite"),
        OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?;
    conn.execute_batch("BEGIN; PRAGMA trusted_schema=OFF;")?;
    let writer_locked = match fs::File::open(state.join("writer.lock"))?.try_lock_shared() {
        Ok(()) => false,
        Err(fs::TryLockError::WouldBlock) => true,
        Err(fs::TryLockError::Error(err)) => return Err(err.into()),
    };
    let last: String = conn.query_row(
        "SELECT details FROM audit WHERE kind='start' ORDER BY seq DESC LIMIT 1",
        [],
        |r| r.get(0),
    )?;
    let config: Value = serde_json::from_str(&last)?;
    let now = now_ms();
    let mut states = BTreeMap::<String, u64>::new();
    let mut oldest = 0;
    let mut generation = 0;
    let mut charged = 0;
    let mut reserved = 0;
    let (mut reserved_vcpus, mut group_vcpus) = (0u64, 0u64);
    let all = crate::store::slots(&conn)?;
    let host = crate::catalog::Used::total(&all);
    // Pool fields retain their v1 interpretation. Shared members and parked
    // sessions already have a physical slot, so never sum them into capacity.
    for slot in all.into_iter().filter(|s| s.pooled) {
        reserved_vcpus += u64::from(slot.vcpus);
        reserved += slot.reserved_mib;
        if slot.group.is_some() {
            charged += slot.reserved_mib;
            group_vcpus += u64::from(slot.vcpus);
        }
        if !matches!(slot.state.as_str(), "ready" | "leased") {
            oldest = oldest.max(now.saturating_sub(slot.changed_ms));
        }
        generation = generation.max(slot.generation);
        *states.entry(slot.state).or_default() += 1;
    }
    let free = crate::config::space(state)?;
    // A daemon from before inode admission had a byte-only threshold.
    let min_inodes = config["min_free_inodes"].as_u64().unwrap_or_default();
    let recent = count(
        &conn,
        "SELECT count(*) FROM
        (SELECT kind FROM audit ORDER BY seq DESC LIMIT 1000) WHERE kind='quarantine'",
    )?;
    let seq = count(&conn, "SELECT coalesce(max(seq),0) FROM audit")?;
    let last_quarantine = count(
        &conn,
        "SELECT coalesce(max(seq),0) FROM audit WHERE kind='quarantine'",
    )?;
    let last_gap = count(
        &conn,
        "SELECT coalesce(max(seq),0) FROM audit WHERE kind IN ('pool_cpu','revoked')
          AND json_extract(details,'$.cpu_us') IS NULL",
    )?;
    let pending = count(
        &conn,
        "SELECT count(*) FROM requests WHERE admitting=1 AND reply IS NULL",
    )?;
    let gate = crate::store::pool_gate(&conn)?;
    let memory = crate::pressure::Headroom::read(
        config["min_available_memory_mib"]
            .as_u64()
            .unwrap_or_default(),
    );
    let schema = count(&conn, "PRAGMA user_version")?;
    let used = if schema >= 3 {
        Some(crate::artifacts::total(&conn)?)
    } else {
        None
    };
    let mut report = json!({
        "runtime_version":config["runtime_version"],
        "checked_ms":now,"writer_locked":writer_locked,
        "paused":crate::config::pool_paused(state),
        "draining":crate::config::pool_draining(state) || gate.blocked,
        "reset_blocked":gate.blocked,"reset_fault_seq":gate.blocked.then_some(gate.seq),
        "strategy":config["strategy"],
        "target":config["warm_target"],"capacity":config["capacity"],
        "states":states,"oldest_transition_ms":oldest,
        "max_live_generation":generation,"max_snapshot_resets":config["max_resets"],
        "reserved_mib":reserved,"groups_mib":charged,"pool_mib":reserved-charged,
        "reserved_vcpus":reserved_vcpus,"groups_vcpus":group_vcpus,"pool_vcpus":reserved_vcpus-group_vcpus,
        "host_vcpus":config["host_vcpus"],"host_memory_mib":config["host_memory_mib"],
        "memory_pressure":memory.blocked(),"memory_available_mib":memory.available,
        "min_available_memory_mib":memory.threshold,
        "storage_available_mib":free.mib,"min_free_mib":config["min_free_mib"],
        "storage_available_inodes":free.inodes,"min_free_inodes":min_inodes,
        "storage_pressure":config["min_free_mib"].as_u64().map(|limit|free.low(limit,min_inodes)),
        "quarantines_last_1000_events":recent,"last_seq":seq,
        "last_quarantine_seq":last_quarantine,"last_unknown_cpu_seq":last_gap,
        "pending_admissions":pending,"ledger_bytes":ledger_bytes(state)?
    });
    let (parked, shared) = if schema >= 5 {
        (
            Some(count(
                &conn,
                "SELECT count(*) FROM retained WHERE parked_ms IS NOT NULL",
            )?),
            Some(count(
                &conn,
                "SELECT count(*) FROM shared_members m
                JOIN agents a ON a.id=m.lease WHERE a.phase='leased'
                AND m.closing_ms IS NULL AND m.closed_ms IS NULL",
            )?),
        )
    } else {
        (None, None)
    };
    report["host_reservations"] = json!({
        "slots":host.slots, "vcpus":host.vcpus, "mib":host.mib,
        "parked_sessions":parked, "shared_members":shared,
    });
    report["workspace"] = crate::workspace::totals(&conn)?;
    report["volumes"] = crate::volume::totals(&conn)?;
    report["artifact_bytes"] = json!(used);
    for key in [
        "workspace_budget_bytes",
        "volume_budget_bytes",
        "artifact_budget_bytes",
    ] {
        report[key] = config[key].clone();
    }
    Ok(report)
}

pub fn inspect(state: &Path) -> Result<Value> {
    let free = crate::config::space(state)?;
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
    let shaped = count(
        &conn,
        "SELECT count(*) FROM pragma_table_info('slots') WHERE name='vcpus'",
    )? > 0;
    let cpus = if shaped {
        ensure!(
            count(
                &conn,
                "SELECT count(*) FROM slots s JOIN agents a ON a.id=s.agent WHERE a.vcpus<>s.vcpus"
            )? == 0,
            "slot and lease CPU mismatch"
        );
        "sum(s.vcpus)"
    } else {
        "count(*)"
    };
    ensure!(
        count(
            &conn,
            &format!(
                "SELECT count(*) FROM (
        SELECT g.id FROM groups g JOIN slots s ON g.id=s.charged_to GROUP BY g.id
        HAVING {cpus}>g.cpu OR SUM(s.reserved_mib)>g.memory_mib OR g.state='deleted')"
            )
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
    let reserved_vcpus = count(&conn, &format!("SELECT coalesce({cpus},0) FROM slots s"))?;
    let group_vcpus = count(
        &conn,
        &format!("SELECT coalesce({cpus},0) FROM slots s WHERE charged_to IS NOT NULL"),
    )?;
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
    let pooled = count(&conn, "SELECT count(*) FROM slots WHERE pooled=1")?;
    let snapshots = count(&conn, "SELECT count(*) FROM slots WHERE reusable=1")?;
    ensure!(
        count(&conn, "SELECT count(*) FROM slots WHERE
            (reusable=1 AND pooled<>1) OR (reusable=0 AND generation<>0)
            OR (proof IS NOT NULL AND (json_extract(proof,'$.baseline_sha256') IS NOT NULL)<>reusable)")? == 0,
        "invalid pool class or baseline"
    );
    let used = if count(&conn, "PRAGMA user_version")? >= 3 {
        Some(crate::artifacts::check_total(&conn)?)
    } else {
        None
    };
    Ok(
        json!({"checked_ms":now_ms(),"ledger":"ok","slots":slots,"states":by_state,
        "artifact_bytes":used,"workspace":crate::workspace::totals(&conn)?,"volumes":crate::volume::totals(&conn)?,
        "pooled_slots":pooled,"snapshot_slots":snapshots,"pool_paused":crate::config::pool_paused(state),
        "pool_draining":crate::config::pool_draining(state) || crate::store::pool_gate(&conn)?.blocked,
        "storage_available_mib":free.mib,"storage_available_inodes":free.inodes,
        "reserved_vcpus":reserved_vcpus,"groups_vcpus":group_vcpus,"pool_vcpus":reserved_vcpus-group_vcpus,
        "reserved_mib":total,"groups_mib":charged,"pool_mib":total-charged,
        "created":created,"destroyed":retired,"reset_verified":resets,
        "settled_cpu_us":{"pool":pool_cpu,"groups":group_cpu,"unknown_intervals":missing}}),
    )
}

//! Operator-only text exposition. No network listener, request details or tenant labels.
use anyhow::{Context, Result, ensure};
use serde_json::Value;
use std::fmt::Write;

const STATES: [&str; 7] = [
    "preparing",
    "ready",
    "binding",
    "leased",
    "draining",
    "resetting",
    "retiring",
];

fn scalar(status: &Value, key: &str) -> Result<u64> {
    status[key]
        .as_u64()
        .with_context(|| format!("invalid {key}"))
}

fn bytes(status: &Value, key: &str) -> Result<u64> {
    scalar(status, key)?
        .checked_mul(1 << 20)
        .context("byte conversion overflow")
}

fn gauge(out: &mut String, name: &str, help: &str) -> std::fmt::Result {
    writeln!(out, "# HELP agentbox_{name} {help}")?;
    writeln!(out, "# TYPE agentbox_{name} gauge")
}

/// Construct a complete sample before writing to stdout. All names and
/// label values are static, including the zero series for missing states.
pub fn render(status: &Value) -> Result<String> {
    let states = status["states"]
        .as_object()
        .context("missing pool states")?;
    ensure!(
        states.keys().all(|key| STATES.contains(&key.as_str())),
        "unexpected pool state"
    );
    let mut out = String::new();
    gauge(
        &mut out,
        "pool_slots",
        "Global VM reservations by lifecycle state.",
    )?;
    for name in STATES {
        let count = match states.get(name) {
            None => 0,
            Some(n) => n.as_u64().context("invalid slot count")?,
        };
        writeln!(out, "agentbox_pool_slots{{state=\"{name}\"}} {count}")?;
    }
    gauge(
        &mut out,
        "pool_reserved_bytes",
        "Logical memory reserved for global VMs by current payer.",
    )?;
    for (payer, key) in [("pool", "pool_mib"), ("groups", "groups_mib")] {
        writeln!(
            out,
            "agentbox_pool_reserved_bytes{{payer=\"{payer}\"}} {}",
            bytes(status, key)?
        )?;
    }
    gauge(
        &mut out,
        "pool_reserved_vcpus",
        "CPU reservations for global VMs by current payer.",
    )?;
    for (payer, key) in [("pool", "pool_vcpus"), ("groups", "groups_vcpus")] {
        writeln!(
            out,
            "agentbox_pool_reserved_vcpus{{payer=\"{payer}\"}} {}",
            scalar(status, key)?
        )?;
    }
    for (name, key, help) in [
        (
            "pool_paused",
            "paused",
            "Emergency revocation of all global leases is requested.",
        ),
        (
            "pool_draining",
            "draining",
            "Global inventory is draining for maintenance or after a reset fault.",
        ),
        (
            "pool_reset_blocked",
            "reset_blocked",
            "A reset fault awaits operator acknowledgement.",
        ),
        (
            "host_writer_locked",
            "writer_locked",
            "The state directory writer lock was held at collection time.",
        ),
        (
            "host_storage_pressure",
            "storage_pressure",
            "At least one storage admission watermark is breached.",
        ),
        (
            "host_memory_pressure",
            "memory_pressure",
            "Configured memory admission watermark is breached or unavailable.",
        ),
    ] {
        let enabled = status[key]
            .as_bool()
            .with_context(|| format!("invalid {key}"))?;
        gauge(&mut out, name, help)?;
        writeln!(out, "agentbox_{name} {}", u8::from(enabled))?;
    }
    gauge(
        &mut out,
        "host_storage_available_inodes",
        "Minimum available inodes on reporting state and slot volumes, or NaN if unknown.",
    )?;
    if status["storage_available_inodes"].is_null() {
        writeln!(out, "agentbox_host_storage_available_inodes NaN")?;
    } else {
        writeln!(
            out,
            "agentbox_host_storage_available_inodes {}",
            scalar(status, "storage_available_inodes")?
        )?;
    }
    for (key, help) in [
        (
            "artifact_bytes",
            "Live Group object payloads, excluding database overhead.",
        ),
        (
            "artifact_budget_bytes",
            "Host budget for live Group object payloads.",
        ),
        (
            "workspace_budget_bytes",
            "Host budget for published and staged Group project trees.",
        ),
    ] {
        let name = format!("host_{key}");
        gauge(&mut out, &name, help)?;
        if status[key].is_null() {
            writeln!(out, "agentbox_{name} NaN")?;
        } else {
            writeln!(out, "agentbox_{name} {}", scalar(status, key)?)?;
        }
    }
    for (key, help) in [
        ("bytes", "Published project bytes across all Groups."),
        (
            "staged_bytes",
            "Space reserved for uncommitted Group projects.",
        ),
        (
            "uploaded_bytes",
            "Received project bytes within staging reservations.",
        ),
    ] {
        let name = format!("host_workspace_{key}");
        gauge(&mut out, &name, help)?;
        if status["workspace"].is_null() {
            writeln!(out, "agentbox_{name} NaN")?;
        } else {
            writeln!(
                out,
                "agentbox_{name} {}",
                scalar(&status["workspace"], key)?
            )?;
        }
    }
    for (name, value, help) in [
        (
            "host_capacity_slots",
            scalar(status, "capacity")?,
            "Configured limit for private and global VM reservations combined.",
        ),
        (
            "host_pending_admissions",
            scalar(status, "pending_admissions")?,
            "Durable admission requests without a final reply.",
        ),
        (
            "host_ledger_bytes",
            scalar(status, "ledger_bytes")?,
            "Combined logical length of the SQLite database, WAL and shared memory files.",
        ),
        (
            "host_storage_available_bytes",
            bytes(status, "storage_available_mib")?,
            "Minimum available space on state and slot volumes, rounded down to MiB.",
        ),
        (
            "host_storage_watermark_bytes",
            bytes(status, "min_free_mib")?,
            "Minimum free disk space required for admission.",
        ),
        (
            "host_storage_watermark_inodes",
            scalar(status, "min_free_inodes")?,
            "Minimum available inodes required for admission on reporting volumes.",
        ),
        (
            "host_last_quarantine_sequence",
            scalar(status, "last_quarantine_seq")?,
            "Latest quarantine event sequence or zero when absent.",
        ),
        (
            "host_last_unknown_cpu_sequence",
            scalar(status, "last_unknown_cpu_seq")?,
            "Latest sequence for a missing CPU measurement or zero when absent.",
        ),
        (
            "pool_target_slots",
            scalar(status, "target")?,
            "Desired count of ready global VMs.",
        ),
        (
            "pool_max_live_generation",
            scalar(status, "max_live_generation")?,
            "Highest generation among current global reservations, or zero if empty.",
        ),
    ] {
        gauge(&mut out, name, help)?;
        writeln!(out, "agentbox_{name} {value}")?;
    }
    for (name, key, help) in [
        (
            "pool_oldest_transition_seconds",
            "oldest_transition_ms",
            "Age of the oldest global transition, excluding ready and leased VMs.",
        ),
        (
            "host_sample_timestamp_seconds",
            "checked_ms",
            "Unix time of this operator sample.",
        ),
    ] {
        let ms = scalar(status, key)?;
        gauge(&mut out, name, help)?;
        writeln!(out, "agentbox_{name} {}.{:03}", ms / 1000, ms % 1000)?;
    }
    Ok(out)
}

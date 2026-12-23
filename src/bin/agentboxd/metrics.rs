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

/// Old ledgers and hosts with memory sampling disabled have unknown fields.
/// Only a null value denotes absence. Never turn a malformed sample into zero.
fn reading(
    out: &mut String,
    name: &str,
    help: &str,
    source: &Value,
    key: &str,
    mib: bool,
) -> Result<()> {
    gauge(out, name, help)?;
    if source.is_null() || source.get(key).is_some_and(Value::is_null) {
        writeln!(out, "agentbox_{name} NaN")?;
    } else {
        let value = if mib {
            bytes(source, key)?
        } else {
            scalar(source, key)?
        };
        writeln!(out, "agentbox_{name} {value}")?;
    }
    Ok(())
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
    reading(
        &mut out,
        "host_storage_available_inodes",
        "Minimum available inodes on reporting state and slot volumes, or NaN if unknown.",
        status,
        "storage_available_inodes",
        false,
    )?;
    for (name, key, help) in [
        (
            "host_capacity_bytes",
            "host_memory_mib",
            "Host memory reservation budget including VM overhead.",
        ),
        (
            "host_memory_available_bytes",
            "memory_available_mib",
            "MemAvailable estimate, or NaN if disabled or unreadable.",
        ),
        (
            "host_memory_watermark_bytes",
            "min_available_memory_mib",
            "Minimum available memory for admission, zero when disabled.",
        ),
    ] {
        reading(&mut out, name, help, status, key, true)?;
    }
    reading(
        &mut out,
        "host_capacity_vcpus",
        "Configured vCPU limit across private and global VMs.",
        status,
        "host_vcpus",
        false,
    )?;
    let reservations = &status["host_reservations"];
    for (name, key, help) in [
        (
            "host_reserved_slots",
            "slots",
            "All physical VM reservations including private and retiring VMs.",
        ),
        (
            "host_reserved_vcpus",
            "vcpus",
            "Summed vCPUs of all physical VM reservations.",
        ),
        (
            "host_parked_sessions",
            "parked_sessions",
            "Parked private sessions, already counted in reservations.",
        ),
        (
            "host_shared_members",
            "shared_members",
            "Active logical members of shared private VMs.",
        ),
    ] {
        reading(&mut out, name, help, reservations, key, false)?;
    }
    reading(
        &mut out,
        "host_reserved_bytes",
        "Memory reserved for all private and global VMs.",
        reservations,
        "mib",
        true,
    )?;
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
        (
            "volume_budget_bytes",
            "Host budget for distinct blocks of named Group volumes.",
        ),
    ] {
        reading(&mut out, &format!("host_{key}"), help, status, key, false)?;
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
        reading(
            &mut out,
            &format!("host_workspace_{key}"),
            help,
            &status["workspace"],
            key,
            false,
        )?;
    }
    for (name, key, help) in [
        (
            "host_volumes",
            "count",
            "Number of named Group volumes, including sealed forks.",
        ),
        (
            "host_volume_logical_bytes",
            "logical_bytes",
            "Sum of all named volume tree sizes before block sharing.",
        ),
        (
            "host_volume_stored_bytes",
            "stored_bytes",
            "Bytes charged for distinct volume blocks across Groups.",
        ),
    ] {
        reading(&mut out, name, help, &status["volumes"], key, false)?;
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

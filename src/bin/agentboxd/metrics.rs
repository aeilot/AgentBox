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
    writeln!(out, "# TYPE agentbox_pool_slots gauge")?;
    for name in STATES {
        let count = match states.get(name) {
            None => 0,
            Some(n) => n.as_u64().context("invalid slot count")?,
        };
        writeln!(out, "agentbox_pool_slots{{state=\"{name}\"}} {count}")?;
    }
    writeln!(out, "# TYPE agentbox_pool_reserved_bytes gauge")?;
    for (payer, key) in [("pool", "pool_mib"), ("groups", "groups_mib")] {
        writeln!(
            out,
            "agentbox_pool_reserved_bytes{{payer=\"{payer}\"}} {}",
            bytes(status, key)?
        )?;
    }
    for (name, key) in [
        ("pool_paused", "paused"),
        ("pool_draining", "draining"),
        ("pool_reset_blocked", "reset_blocked"),
        ("host_writer_locked", "writer_locked"),
        ("host_storage_pressure", "storage_pressure"),
    ] {
        let enabled = status[key]
            .as_bool()
            .with_context(|| format!("invalid {key}"))?;
        writeln!(
            out,
            "# TYPE agentbox_{name} gauge\nagentbox_{name} {}",
            u8::from(enabled)
        )?;
    }
    writeln!(out, "# TYPE agentbox_host_storage_available_inodes gauge")?;
    if status["storage_available_inodes"].is_null() {
        writeln!(out, "agentbox_host_storage_available_inodes NaN")?;
    } else {
        writeln!(
            out,
            "agentbox_host_storage_available_inodes {}",
            scalar(status, "storage_available_inodes")?
        )?;
    }
    for (name, value) in [
        ("host_capacity_slots", scalar(status, "capacity")?),
        (
            "host_pending_admissions",
            scalar(status, "pending_admissions")?,
        ),
        ("host_ledger_bytes", scalar(status, "ledger_bytes")?),
        (
            "host_storage_available_bytes",
            bytes(status, "storage_available_mib")?,
        ),
        (
            "host_storage_watermark_bytes",
            bytes(status, "min_free_mib")?,
        ),
        (
            "host_storage_watermark_inodes",
            scalar(status, "min_free_inodes")?,
        ),
        (
            "host_last_quarantine_sequence",
            scalar(status, "last_quarantine_seq")?,
        ),
        (
            "host_last_unknown_cpu_sequence",
            scalar(status, "last_unknown_cpu_seq")?,
        ),
        ("pool_target_slots", scalar(status, "target")?),
        (
            "pool_max_live_generation",
            scalar(status, "max_live_generation")?,
        ),
    ] {
        writeln!(out, "# TYPE agentbox_{name} gauge\nagentbox_{name} {value}")?;
    }
    for (name, key) in [
        ("pool_oldest_transition_seconds", "oldest_transition_ms"),
        ("host_sample_timestamp_seconds", "checked_ms"),
    ] {
        let ms = scalar(status, key)?;
        writeln!(
            out,
            "# TYPE agentbox_{name} gauge\nagentbox_{name} {}.{:03}",
            ms / 1000,
            ms % 1000
        )?;
    }
    Ok(out)
}

//! A Group owns the policy. A charged slot holds an exact copy until revocation.
//! A policy change requires an idle Group, so it never rewrites a live VM.
use crate::{config::Identity, runtime::Runtime, session, store, validate};
use agentbox::protocol::{Error, ResourceCommand, ResourcePolicy, Response};
use anyhow::{Result, ensure};
use rusqlite::{Connection, Row, params};
use serde_json::json;

pub fn encode(policy: ResourcePolicy) -> Result<Option<String>> {
    policy.validate()?;
    if policy == ResourcePolicy::default() {
        return Ok(None);
    }
    Ok(Some(serde_json::to_string(&policy)?))
}

pub fn read(row: &Row<'_>) -> rusqlite::Result<ResourcePolicy> {
    let idx = match row.as_ref().column_index("resource_policy") {
        Ok(i) => i,
        // A read-only pool inspection may precede migration.
        Err(rusqlite::Error::InvalidColumnName(_)) => return Ok(ResourcePolicy::default()),
        Err(e) => return Err(e),
    };
    let Some(encoded) = row.get::<_, Option<String>>(idx)? else {
        return Ok(ResourcePolicy::default());
    };
    let decode = || -> Result<ResourcePolicy> {
        let policy: ResourcePolicy = serde_json::from_str(&encoded)?;
        policy.validate()?;
        Ok(policy)
    };
    decode().map_err(|err| {
        rusqlite::Error::FromSqlConversionFailure(
            idx,
            rusqlite::types::Type::Text,
            err.into_boxed_dyn_error(),
        )
    })
}

pub fn policy(db: &Connection, gid: &str) -> Result<ResourcePolicy> {
    Ok(db.query_row("SELECT resource_policy FROM groups WHERE id=?", [gid], read)?)
}

pub fn migrate(db: &Connection) -> Result<()> {
    for (table, rule) in [
        ("groups", ""),
        (
            "slots",
            " CHECK(resource_policy IS NULL OR charged_to IS NOT NULL)",
        ),
    ] {
        let exists: bool = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?) WHERE name='resource_policy')",
            [table],
            |row| row.get(0),
        )?;
        if !exists {
            db.execute_batch(&format!(
                "ALTER TABLE {table} ADD COLUMN resource_policy TEXT{rule}"
            ))?;
        }
    }
    let mut rows =
        db.prepare("SELECT resource_policy FROM groups WHERE resource_policy IS NOT NULL")?;
    for entry in rows.query_map([], read)? {
        entry?;
    }
    let drift: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM slots s LEFT JOIN groups g ON s.charged_to=g.id
           WHERE s.resource_policy IS NOT g.resource_policy)",
        [],
        |r| r.get(0),
    )?;
    ensure!(
        !drift,
        "reservation has a different resource policy than its owner"
    );
    Ok(())
}

fn configure(
    db: &Connection,
    who: &Identity,
    gid: &str,
    version: u64,
    policy: ResourcePolicy,
) -> Result<serde_json::Value> {
    let current = store::group(db, &who.principal, gid, true)?;
    ensure!(
        current["version"] == version,
        Error::conflict("stale configuration version")
    );
    ensure!(
        store::usage(db, gid)? == (0, 0),
        Error::conflict("resource policy requires an idle Group")
    );
    db.execute(
        "UPDATE groups SET resource_policy=?,version=version+1 WHERE id=?",
        params![encode(policy)?, gid],
    )?;
    store::audit(
        db,
        "resource_policy",
        json!({"group":gid,"policy":policy,"version":version+1}),
    )?;
    store::group(db, &who.principal, gid, true)
}

impl crate::config::Config {
    pub fn allow_policy(&self, policy: ResourcePolicy, who: &Identity) -> Result<()> {
        if policy != ResourcePolicy::default() {
            ensure!(who.allow_resource_policy, Error::denied());
            let root = self.cgroup.as_ref().ok_or_else(|| {
                Error::new("Unsupported", "resource policy requires cgroup enforcement")
            })?;
            if policy.cpu_burst_us_per_vcpu != 0 {
                ensure!(
                    root.join("cpu.max.burst").try_exists()?,
                    Error::new("Unsupported", "CPU burst unavailable")
                );
            }
        }
        Ok(())
    }
}

impl Runtime {
    pub fn resource_command(
        &self,
        who: &Identity,
        command: &ResourceCommand,
        id: &str,
    ) -> Result<Response> {
        let (group, change) = match command {
            ResourceCommand::ConfigureResources {
                group,
                version,
                policy,
            } => {
                ensure!(who.allow_resource_policy, Error::denied());
                ensure!(
                    *version > 0 && *version < i64::MAX as u64,
                    Error::invalid("version")
                );
                policy.validate()?;
                self.cfg.allow_policy(*policy, who)?;
                ensure!(
                    self.cfg.cgroup.is_some(),
                    Error::new("Unsupported", "resource policy requires cgroup enforcement")
                );
                (group, Some((*version, *policy)))
            }
            ResourceCommand::ReclaimIdle { group } => (group, None),
        };
        validate::handle(group)?;
        validate::key(id)?;
        let key = store::Key::group(&who.principal, group, id, command)?;
        let response = self.db.local(&key, |db| {
            if let Some((version, policy)) = change {
                ensure!(
                    !self.cfg.storage_pressure()?,
                    Error::new("StoragePressure", "host storage below watermark")
                );
                return configure(db, who, group, version, policy);
            }
            store::group(db, &who.principal, group, true)?;
            // Select and retire in one transaction with checkout. A replay of
            // this request must never collect a newly parked session.
            let mut count = 0;
            let mut mib = 0;
            let mut vcpus = 0;
            for slot in session::parked(db)?
                .into_iter()
                .filter(|s| s.group.as_ref() == Some(group))
            {
                store::retire(db, &slot.id)?;
                count += 1;
                mib += slot.reserved_mib;
                vcpus += slot.vcpus;
            }
            Ok(json!({"retiring":count,"reserved_mib":mib,"vcpus":vcpus}))
        })?;
        self.changed.notify_waiters();
        Ok(response)
    }
}

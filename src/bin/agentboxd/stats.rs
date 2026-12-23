//! Group reports never contain host instance IDs or another tenant's counters.
use crate::{now_ms, runtime::Runtime, store};
use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

impl Runtime {
    fn sample(&self, db: &Connection, gid: &str) -> Result<Value> {
        let (mut cpu, mut peak, mut complete): (u64, u64, bool) = db.query_row(
            "SELECT cpu_us,peak_bytes,complete FROM groups WHERE id=?",
            [gid],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )?;
        let mut bytes = 0;
        let mut binding = 0;
        let mut leased = 0;
        let mut draining = 0;
        let enforced = self.cfg.cgroup.is_some();
        complete &= enforced;
        let mut memory_complete = enforced;
        for s in store::slots(db)?
            .into_iter()
            .filter(|s| s.group.as_deref() == Some(gid))
        {
            match s.state.as_str() {
                "binding" => binding += 1,
                "leased" => leased += 1,
                _ => draining += 1,
            }
            let Some(leaf) = self.cfg.leaf(&s) else {
                continue;
            };
            if let Ok(n) = leaf.memory() {
                bytes += n;
            } else {
                memory_complete = false;
            }
            if let Some(delta) = s
                .cpu_start
                .zip(leaf.cpu().ok())
                .and_then(|(a, b)| b.checked_sub(a))
            {
                cpu += delta;
            } else {
                complete = false;
            }
        }
        if bytes > peak {
            peak = bytes;
            db.execute(
                "UPDATE groups SET peak_bytes=? WHERE id=?",
                params![bytes, gid],
            )?;
        }
        let (assigned, reserved) = store::usage(db, gid)?;
        let (objects, storage) = crate::artifacts::usage(db, gid)?;
        let parked: u64 = db.query_row(
            "SELECT count(*) FROM retained WHERE gid=? AND parked_ms IS NOT NULL",
            [gid],
            |r| r.get(0),
        )?;
        let resetting: u64 = db.query_row(
            "SELECT count(*) FROM agents WHERE gid=? AND phase='resetting'",
            [gid],
            |r| r.get(0),
        )?;
        Ok(json!({
            "usage":{"cpu_us":complete.then_some(cpu),"measured_cpu_us":enforced.then_some(cpu),
                "memory_current_bytes":memory_complete.then_some(bytes),
                "memory_peak_sampled_bytes":enforced.then_some(peak),"reserved_bytes":reserved*1048576,
                "storage_bytes":storage,"artifact_count":objects,"complete":complete && memory_complete},
            "leases":{"binding":binding,"parked":parked,"leased":leased,"draining":draining,"resetting":resetting},
            "allocated_cpu":assigned,"frozen_cpu":store::freezing(db,gid)?,
        }))
    }
    pub fn sample_active(&self) -> Result<()> {
        if self.cfg.cgroup.is_none() {
            return Ok(());
        }
        self.db.write(|db| {
            let mut stmt =
                db.prepare("SELECT DISTINCT charged_to FROM slots WHERE charged_to IS NOT NULL")?;
            for gid in stmt.query_map([], |r| r.get::<_, String>(0))? {
                self.sample(db, &gid?)?;
            }
            Ok(())
        })
    }
    pub fn stats(&self, owner: &str, gid: &str) -> Result<Value> {
        self.db.write(|db|{
            let mut config=store::group(db,owner,gid,false)?;
            let sample=self.sample(db,gid)?;
            config["sampled_ms"]=json!(now_ms());
            config["allocated_cpu"]=sample["allocated_cpu"].clone();
            config["frozen_cpu"]=sample["frozen_cpu"].clone();
            config["memory_bytes"]=json!(config["memory_mib"].as_u64().unwrap()*1048576);
            let mut agents=store::agents(db,gid)?;
            // Retained handles and shared members only exist on ordinary
            // microVMs. Nested profiles always expose the physical lease ID.
            let slots = store::slots(db)?;
            for a in agents["agents"].as_array_mut().unwrap() {
                let machine = slots.iter()
                    .find(|s| s.agent.as_deref() == a["id"].as_str() && s.group.as_deref() == Some(gid))
                    .and_then(|slot| self.cfg.catalog.for_slot(slot));
                a["isolation"] = json!(machine.map_or("microvm", |m| m.isolation()));
            }
            Ok(json!({"config":config,"workspace":crate::workspace::info(db,gid)?,"volumes":crate::volume::usage(db,gid)?,"usage":sample["usage"],"leases":sample["leases"],"agents":agents["agents"]}))
        })
    }
}

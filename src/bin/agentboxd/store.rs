//! The ledger is the sole allocator. Its synchronous critical sections contain
//! only local SQLite operations, never VM calls or client I/O.
use super::{now_ms, vm::Proof};
use agentbox::protocol::{Command, Error, ExecOptions, ResourcePolicy, Response, id};
use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, Row, TransactionBehavior, params};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{path::Path, sync::Mutex, time::Duration};

pub struct Store(Mutex<Connection>);

#[derive(Clone)]
pub struct Key {
    owner: String,
    scope: String,
    pub id: String,
    fingerprint: String,
    admitting: bool,
}

impl Key {
    pub fn admission(mut self) -> Self {
        self.admitting = true;
        self
    }
    pub fn group(
        owner: &str,
        gid: &str,
        key: &str,
        command: &impl serde::Serialize,
    ) -> Result<Self> {
        Ok(Self {
            owner: owner.into(),
            scope: gid.into(),
            admitting: false,
            id: key.into(),
            fingerprint: hex::encode(Sha256::digest(serde_json::to_vec(command)?)),
        })
    }
    pub fn with_context(
        owner: &str,
        command: &Command,
        key: &str,
        context: &ExecOptions,
    ) -> Result<Self> {
        if context.is_empty() {
            return Self::new(owner, command, key);
        }
        // A tuple cannot collide with the v1 command object. Environment
        // iteration is ordered and the ledger only receives the fingerprint.
        Self::encoded(
            owner,
            command,
            key,
            serde_json::to_vec(&(command, context))?,
        )
    }
    pub fn new(owner: &str, command: &Command, key: &str) -> Result<Self> {
        Self::encoded(owner, command, key, serde_json::to_vec(command)?)
    }
    fn encoded(owner: &str, command: &Command, key: &str, encoded: Vec<u8>) -> Result<Self> {
        Ok(Self {
            owner: owner.into(),
            scope: command.scope().into(),
            admitting: matches!(command, Command::Spawn { .. }),
            id: key.into(),
            fingerprint: hex::encode(Sha256::digest(encoded)),
        })
    }
    pub fn resumable(&self, db: &Connection) -> Result<Option<Response>> {
        match self.cached(db) {
            Ok(None) => {
                self.begin(db)?;
                Ok(None)
            }
            Err(e)
                if e.downcast_ref::<Error>()
                    .is_some_and(|e| e.code == "OutcomeUnknown") =>
            {
                Ok(None)
            }
            other => other,
        }
    }
    pub fn cached(&self, db: &Connection) -> Result<Option<Response>> {
        let row = db
            .query_row(
                "SELECT fingerprint,reply FROM requests WHERE owner=? AND scope=? AND key=?",
                params![self.owner, self.scope, self.id],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?)),
            )
            .optional()?;
        match row {
            None => Ok(None),
            Some((hash, _)) if hash != self.fingerprint => {
                Err(Error::conflict("request ID already used with different parameters").into())
            }
            Some((_, Some(response))) => Ok(Some(serde_json::from_str(&response)?)),
            Some((_, None)) => Err(Error::unknown().into()),
        }
    }
    pub fn begin(&self, db: &Connection) -> Result<()> {
        db.execute(
            "INSERT INTO requests(owner,scope,key,fingerprint,admitting,created_ms) VALUES(?,?,?,?,?,?)",
            params![self.owner, self.scope, self.id, self.fingerprint, self.admitting, now_ms()],
        )?;
        Ok(())
    }
    pub fn finish(&self, db: &Connection, response: &Response) -> Result<()> {
        ensure!(db.execute("UPDATE requests SET reply=? WHERE owner=? AND scope=? AND key=? AND fingerprint=? AND reply IS NULL",
            params![serde_json::to_string(response)?,self.owner,self.scope,self.id,self.fingerprint])?==1,
            "operation not pending");
        Ok(())
    }
}

#[derive(Clone, Debug)]
pub struct Slot {
    pub id: String,
    pub state: String,
    pub agent: Option<String>,
    pub group: Option<String>,
    pub generation: u64,
    pub proof: Option<Proof>,
    pub pooled: bool,
    pub reusable: bool,
    pub policy: String,
    pub resources: ResourcePolicy,
    pub reserved_mib: u64,
    pub vcpus: u32,
    pub changed_ms: i64,
    pub cpu_start: Option<u64>,
    pub pool_start: Option<u64>,
    pub final_cpu: Option<u64>,
}
impl Slot {
    fn read(r: &Row<'_>) -> rusqlite::Result<Self> {
        let proof = r
            .get::<_, Option<String>>("proof")?
            .map(|v| serde_json::from_str(&v))
            .transpose()
            .map_err(|e| {
                rusqlite::Error::FromSqlConversionFailure(
                    0,
                    rusqlite::types::Type::Text,
                    Box::new(e),
                )
            })?;
        Ok(Self {
            id: r.get("id")?,
            state: r.get("state")?,
            agent: r.get("agent")?,
            group: r.get("charged_to")?,
            generation: r.get("generation")?,
            proof,
            pooled: r.get("pooled")?,
            reusable: r.get("reusable")?,
            policy: r.get("policy")?,
            resources: crate::resources::read(r)?,
            reserved_mib: r.get("reserved_mib")?,
            vcpus: match r.as_ref().column_index("vcpus") {
                Ok(index) => r.get(index)?,
                Err(rusqlite::Error::InvalidColumnName(_)) => 1,
                Err(e) => return Err(e),
            },
            changed_ms: r.get("changed_ms")?,
            cpu_start: r.get("cpu_start")?,
            pool_start: r.get("pool_start")?,
            final_cpu: r.get("final_cpu")?,
        })
    }
}

pub fn slot(db: &Connection, id: &str) -> Result<Slot> {
    Ok(db.query_row("SELECT * FROM slots WHERE id=?", [id], Slot::read)?)
}
pub fn slots(db: &Connection) -> Result<Vec<Slot>> {
    let mut stmt = db.prepare("SELECT * FROM slots ORDER BY changed_ms,id")?;
    Ok(stmt
        .query_map([], Slot::read)?
        .collect::<rusqlite::Result<_>>()?)
}
pub fn find_lease(db: &Connection, group: &str, agent: &str) -> Result<Slot> {
    db.query_row(
        "SELECT * FROM slots WHERE agent=? AND charged_to=? AND state='leased'",
        params![agent, group],
        Slot::read,
    )
    .optional()?
    .ok_or_else(|| Error::stale().into())
}
/// A reset failure closes admission in the very transaction that quarantines
/// the VM. Only a subsequent operator resume can supersede the fault.
#[derive(Default)]
pub struct PoolGate {
    pub seq: u64,
    pub blocked: bool,
}

pub fn pool_gate(db: &Connection) -> Result<PoolGate> {
    Ok(db
        .query_row(
            "SELECT seq,kind='pool_reset_fault' FROM audit
         WHERE kind IN ('pool_resume_fence','pool_reset_fault') ORDER BY seq DESC LIMIT 1",
            [],
            |row| {
                Ok(PoolGate {
                    seq: row.get(0)?,
                    blocked: row.get(1)?,
                })
            },
        )
        .optional()?
        .unwrap_or_default())
}

/// A resume completed while a request was asleep invalidates that request.
pub fn pool_epoch(db: &Connection) -> Result<u64> {
    let gate = pool_gate(db)?;
    if gate.blocked {
        return Err(Error::denied().into());
    }
    Ok(gate.seq)
}

pub fn audit(db: &Connection, kind: &str, details: Value) -> Result<()> {
    db.execute(
        "INSERT INTO audit(ts_ms,kind,details) VALUES(?,?,?)",
        params![now_ms(), kind, details.to_string()],
    )?;
    Ok(())
}

impl Store {
    pub fn open(path: &Path) -> Result<Self> {
        let mut db = Connection::open(path)?;
        db.busy_timeout(Duration::from_secs(2))?;
        let version: u32 = db.query_row("PRAGMA user_version", [], |r| r.get(0))?;
        ensure!(version <= 7, "unsupported ledger version {version}");
        db.execute_batch("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON; PRAGMA secure_delete=ON; PRAGMA trusted_schema=OFF;")?;
        let migration = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        if version == 1 {
            // In v1 all pooled instances used snapshots. Existing proofs will
            // still need to pass the new executable and policy fingerprint.
            migration.execute_batch(
                "ALTER TABLE slots ADD COLUMN pooled INTEGER NOT NULL DEFAULT 0 CHECK(pooled IN (0,1));
                 ALTER TABLE slots ADD COLUMN final_cpu INTEGER CHECK(final_cpu IS NULL OR (state='retiring' AND final_cpu>=0));
                 UPDATE slots SET pooled=reusable;",
            )?;
        }
        migration.execute_batch(include_str!("schema.sql"))?;
        for table in ["agents", "slots"] {
            let present: bool = migration.query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?) WHERE name='vcpus')",
                [table],
                |r| r.get(0),
            )?;
            if !present {
                migration.execute_batch(&format!("ALTER TABLE {table} ADD COLUMN vcpus INTEGER NOT NULL DEFAULT 1 CHECK(vcpus BETWEEN 1 AND 16)"))?;
            }
        }
        crate::resources::migrate(&migration)?;
        crate::artifacts::check_total(&migration)?;
        crate::workspace::verify(&migration)?;
        crate::volume::verify(&migration)?;
        migration.commit()?;
        Ok(Self(Mutex::new(db)))
    }
    pub fn read<T>(&self, f: impl FnOnce(&Connection) -> Result<T>) -> Result<T> {
        let db = self
            .0
            .lock()
            .map_err(|_| anyhow::anyhow!("ledger lock poisoned"))?;
        f(&db)
    }
    pub fn write<T>(&self, f: impl FnOnce(&Connection) -> Result<T>) -> Result<T> {
        let mut db = self
            .0
            .lock()
            .map_err(|_| anyhow::anyhow!("ledger lock poisoned"))?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let answer = f(&tx)?;
        tx.commit()?;
        Ok(answer)
    }
    pub fn local(
        &self,
        key: &Key,
        f: impl FnOnce(&Connection) -> Result<Value>,
    ) -> Result<Response> {
        self.write(|db| {
            if let Some(previous) = key.cached(db)? {
                return Ok(previous);
            }
            key.begin(db)?;
            let answer = Response::Ok(f(db)?);
            key.finish(db, &answer)?;
            Ok(answer)
        })
    }
}

fn group_row(row: &Row<'_>) -> rusqlite::Result<Value> {
    Ok(
        json!({"id":row.get::<_,String>("id")?,"name":row.get::<_,String>("name")?,
        "cpu":row.get::<_,u32>("cpu")?,"memory_mib":row.get::<_,u64>("memory_mib")?,
        "version":row.get::<_,u64>("version")?,"state":row.get::<_,String>("state")?,"resource_policy":crate::resources::read(row)?}),
    )
}
pub fn group(db: &Connection, owner: &str, gid: &str, require_open: bool) -> Result<Value> {
    let record = db
        .query_row(
            "SELECT * FROM groups WHERE id=? AND owner=? AND state!='deleted'",
            params![gid, owner],
            group_row,
        )
        .optional()?
        .ok_or_else(Error::not_found)?;
    if require_open && record["state"] != "open" {
        return Err(Error::conflict("group is being deleted").into());
    }
    Ok(record)
}
pub fn groups(db: &Connection, owner: &str) -> Result<Value> {
    let mut stmt = db.prepare(
        "SELECT * FROM groups WHERE owner=? AND state!='deleted' ORDER BY created_ms LIMIT 1024",
    )?;
    let rows: Vec<Value> = stmt
        .query_map([owner], group_row)?
        .collect::<rusqlite::Result<_>>()?;
    Ok(json!({"groups":rows}))
}
pub fn agents(db: &Connection, gid: &str) -> Result<Value> {
    let mut stmt = db.prepare(
        "SELECT coalesce(r.handle,a.id),a.name,a.phase,a.expires_ms,a.batch
         FROM agents a LEFT JOIN retained r ON r.agent=a.id
         WHERE a.gid=? AND a.phase='leased' AND a.name<>':shared' AND r.parked_ms IS NULL
           AND r.switching_ms IS NULL ORDER BY a.rowid",
    )?;
    let mut rows:Vec<Value>=stmt.query_map([gid],|row|Ok(json!({"id":row.get::<_,String>(0)?,
        "name":row.get::<_,String>(1)?,"phase":row.get::<_,String>(2)?,"expires_ms":row.get::<_,i64>(3)?,"batch":row.get::<_,String>(4)?})))?
        .collect::<rusqlite::Result<_>>()?;
    crate::shared::list(db, gid, &mut rows)?;
    Ok(json!({"agents":rows}))
}
pub fn create(
    db: &Connection,
    owner: &str,
    name: &str,
    cpu: u32,
    memory_mib: u64,
) -> Result<Value> {
    let gid = id();
    let total: u64 = db.query_row(
        "SELECT COUNT(*) FROM groups WHERE owner=? AND state!='deleted'",
        [owner],
        |r| r.get(0),
    )?;
    if total >= 256 {
        return Err(Error::capacity().into());
    }
    let created=db.execute("INSERT INTO groups(id,owner,name,cpu,memory_mib,created_ms) VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        params![gid,owner,name,cpu,memory_mib,now_ms()])?;
    if created != 1 {
        return Err(Error::conflict("group name already exists").into());
    }
    audit(
        db,
        "create",
        json!({"owner":owner,"group":gid,"cpu":cpu,"memory_mib":memory_mib}),
    )?;
    group(db, owner, &gid, true)
}

pub fn resize(
    db: &Connection,
    owner: &str,
    gid: &str,
    version: u64,
    cpu: Option<u32>,
    memory: Option<u64>,
) -> Result<Value> {
    let current = group(db, owner, gid, true)?;
    if current["version"] != version {
        return Err(Error::conflict("stale configuration version").into());
    }
    let cpu = cpu
        .map(u64::from)
        .unwrap_or(current["cpu"].as_u64().unwrap());
    let memory = memory.unwrap_or(current["memory_mib"].as_u64().unwrap());
    let (assigned, reserved) = usage(db, gid)?;
    if assigned > cpu || reserved > memory {
        return Err(Error::capacity().into());
    }
    db.execute(
        "UPDATE groups SET cpu=?,memory_mib=?,version=version+1 WHERE id=?",
        params![cpu, memory, gid],
    )?;
    audit(
        db,
        "resize",
        json!({"group":gid,"cpu":cpu,"memory_mib":memory,"version":version+1}),
    )?;
    group(db, owner, gid, true)
}
pub fn usage(db: &Connection, gid: &str) -> Result<(u64, u64)> {
    Ok(db.query_row(
        "SELECT COALESCE(sum(vcpus),0),COALESCE(sum(reserved_mib),0) FROM slots WHERE charged_to=?",
        [gid],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?)
}
pub fn report(db: &Connection, gid: &str, batch: &str) -> Result<Option<Value>> {
    if let Some(members) = crate::shared::report(db, gid, batch)? {
        return Ok(members);
    }
    let (n, reset, destroyed): (u32, u32, u32) = db.query_row(
        "SELECT COUNT(*),COALESCE(sum(phase='reset_verified'),0),COALESCE(sum(phase='destroyed'),0)
         FROM agents WHERE gid=? AND batch=?",
        params![gid, batch],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    if n == 0 {
        return Err(Error::not_found().into());
    }
    Ok((n == reset + destroyed).then(|| json!({"reset_verified":reset,"destroyed":destroyed})))
}

pub fn add_slot(
    db: &Connection,
    pooled: bool,
    reusable: bool,
    policy: &str,
    reserved_mib: u64,
    vcpus: u32,
) -> Result<Slot> {
    ensure!(
        pooled || !reusable,
        "snapshot requires a global reservation"
    );
    let sid = id();
    db.execute("INSERT INTO slots(id,state,pooled,reusable,reserved_mib,policy,changed_ms,vcpus) VALUES(?,'preparing',?,?,?,?,?,?)",
        params![sid,pooled,reusable,reserved_mib,policy,now_ms(),vcpus])?;
    audit(
        db,
        "reserve",
        json!({"slot":sid,"reserved_mib":reserved_mib,"vcpus":vcpus,"policy":policy,"pooled":pooled,"reusable":reusable}),
    )?;
    slot(db, &sid)
}

pub fn ready(db: &Connection, sid: &str, proof: &Proof) -> Result<()> {
    let old = slot(db, sid)?;
    let is_reset = old.state == "resetting";
    let valid = |text: &str, len| text.len() == len && text.bytes().all(|c| c.is_ascii_hexdigit());
    ensure!(
        proof.baseline_sha256.is_some() == old.reusable
            && proof
                .baseline_sha256
                .as_ref()
                .is_none_or(|hash| valid(hash, 64))
            && proof.vm_pid > 1
            && valid(&proof.guest_identity, 32)
            && valid(&proof.boot_id, 32)
            && valid(&proof.verification, 32),
        "incomplete verification"
    );
    ensure!(
        old.group.is_none(),
        "charged instance cannot enter the pool"
    );
    if is_reset {
        let before = old.proof.context("reset without proof")?;
        ensure!(
            old.reusable
                && old.pooled
                && before.baseline_sha256 == proof.baseline_sha256
                && before.boot_id == proof.boot_id
                && before.guest_identity != proof.guest_identity
                && before.vm_pid == proof.vm_pid
                && Some(proof.generation) == old.generation.checked_add(1)
                && proof.verification != before.verification,
            "reset evidence mismatch"
        );
        ensure!(
            db.execute(
                "UPDATE agents SET phase='reset_verified' WHERE id=? AND phase='resetting'",
                [&old.agent]
            )? == 1,
            "lease mismatch"
        );
    } else {
        ensure!(
            old.state == "preparing" && old.generation == 0 && proof.generation == 0,
            "unexpected initial proof"
        );
    }
    db.execute(
        "UPDATE slots SET state='ready',proof=?,generation=?,agent=NULL,changed_ms=? WHERE id=?",
        params![
            serde_json::to_string(proof)?,
            proof.generation,
            now_ms(),
            sid
        ],
    )?;
    audit(
        db,
        if is_reset { "reset_ok" } else { "prepared" },
        json!({"slot":sid,"agent":old.agent,"proof":proof}),
    )
}

#[derive(Debug, Clone)]
pub struct Assignment {
    pub slot: Slot,
    pub agent: String,
    pub name: String,
}

pub fn check_budget(
    db: &Connection,
    owner: &str,
    gid: &str,
    names: &[String],
    mib: u64,
    vcpus: u32,
) -> Result<()> {
    let g = group(db, owner, gid, true)?;
    let (assigned, reserved) = usage(db, gid)?;
    let n = names.len() as u64;
    if reserved + n * mib > g["memory_mib"].as_u64().unwrap()
        || assigned + n * u64::from(vcpus) > g["cpu"].as_u64().unwrap()
    {
        return Err(Error::capacity().into());
    }
    check_names(db, gid, names)
}

pub fn check_names(db: &Connection, gid: &str, names: &[String]) -> Result<()> {
    for name in names {
        if db.query_row("SELECT EXISTS(SELECT 1 FROM agents WHERE gid=?1 AND name=?2 AND phase IN ('binding','leased','draining'))
           OR EXISTS(SELECT 1 FROM shared_members WHERE gid=?1 AND name=?2 AND closed_ms IS NULL)",
            params![gid,name],|r|r.get::<_,bool>(0))?{
            return Err(Error::conflict("agent name already in use").into())
        }
    }
    Ok(())
}
pub fn freezing(db: &Connection, gid: &str) -> Result<u64> {
    Ok(db.query_row(
        "SELECT COALESCE(sum(vcpus),0) FROM agents WHERE gid=? AND closed_ms>?",
        params![gid, now_ms() - 100],
        |r| r.get(0),
    )?)
}

/// Called inside the same write transaction that authorizes and checks the batch.
pub fn bind(
    db: &Connection,
    gid: &str,
    batch: &str,
    names: &[String],
    candidates: &[(Slot, Option<u64>)],
) -> Result<Vec<Assignment>> {
    ensure!(names.len() == candidates.len(), "partial admission");
    let resources = crate::resources::policy(db, gid)?;
    let encoded = crate::resources::encode(resources)?;
    let mut bindings = Vec::new();
    for (name, (s, cpu_start)) in names.iter().zip(candidates) {
        let agent = id();
        db.execute(
            "INSERT INTO agents(id,gid,name,batch,phase,vcpus) VALUES(?,?,?,?,'binding',?)",
            params![agent, gid, name, batch, s.vcpus],
        )?;
        let changed = db.execute(
            "UPDATE slots SET state='binding',agent=?,charged_to=?,cpu_start=?,changed_ms=?,resource_policy=?
          WHERE id=? AND state='ready' AND generation=? AND charged_to IS NULL AND agent IS NULL",
            params![agent, gid, cpu_start, now_ms(), encoded, s.id, s.generation],
        )?;
        ensure!(changed == 1, "lost candidate");
        pool_usage(db, s, *cpu_start)?;
        audit(
            db,
            "bind",
            json!({"group":gid,"batch":batch,"slot":s.id,"generation":s.generation,
            "agent":agent,"cpu_start":cpu_start,"reserved_mib":s.reserved_mib,"vcpus":s.vcpus,"resource_policy":resources}),
        )?;
        bindings.push(Assignment {
            slot: slot(db, &s.id)?,
            agent,
            name: name.clone(),
        });
    }
    Ok(bindings)
}
pub fn activate(
    db: &Connection,
    key: &Key,
    gid: &str,
    bindings: &[Assignment],
    expires: i64,
    sharing: Option<crate::shared::Join<'_>>,
) -> Result<Response> {
    group(db, &key.owner, gid, true)?;
    let mut result = Vec::new();
    for b in bindings {
        ensure!(db.execute("UPDATE slots SET state='leased',changed_ms=? WHERE id=? AND state='binding' AND agent=? AND charged_to=?",
            params![now_ms(),b.slot.id,b.agent,gid])?==1,"batch no longer binding");
        db.execute(
            "UPDATE agents SET phase='leased',expires_ms=? WHERE id=?",
            params![expires, b.agent],
        )?;
        result.push(json!({"id":b.agent,"name":b.name,"batch":key.id,"expires_ms":expires}));
    }
    audit(
        db,
        "leased",
        json!({"group":gid,"batch":key.id,"agents":result}),
    )?;
    if let Some(join) = sharing {
        ensure!(
            bindings.len() == 1 && !bindings[0].slot.pooled,
            "invalid sharing assignment"
        );
        result = join.attach(db, gid, &key.id, &bindings[0].agent, expires)?;
    }
    let response = Response::Ok(json!({"agents":result}));
    key.finish(db, &response)?;
    Ok(response)
}
pub fn draining(db: &Connection, s: &Slot) -> Result<()> {
    ensure!(db.execute("UPDATE slots SET state='draining',changed_ms=? WHERE id=? AND agent=? AND state IN ('binding','leased')",
        params![now_ms(),s.id,s.agent])?==1,"stale release");
    db.execute("UPDATE agents SET phase='draining' WHERE id=?", [&s.agent])?;
    audit(
        db,
        "draining",
        json!({"slot":s.id,"group":s.group,"agent":s.agent}),
    )
}

fn settle(db: &Connection, s: &Slot, cpu: Option<u64>) -> Result<()> {
    if let Some(gid) = &s.group {
        let delta = s.cpu_start.zip(cpu).and_then(|(a, b)| b.checked_sub(a));
        db.execute(
            "UPDATE groups SET cpu_us=cpu_us+?,complete=complete AND ? WHERE id=?",
            params![delta.unwrap_or_default(), delta.is_some(), gid],
        )?;
        db.execute(
            "UPDATE agents SET closed_ms=? WHERE id=?",
            params![now_ms(), s.agent],
        )?;
        audit(
            db,
            "revoked",
            json!({"group":gid,"slot":s.id,"agent":s.agent,"cpu_us":delta,"cpu_end":cpu}),
        )?;
    }
    Ok(())
}
pub fn revoked(db: &Connection, s: &Slot, cpu: Option<u64>) -> Result<()> {
    ensure!(db.execute("UPDATE slots SET state='resetting',charged_to=NULL,resource_policy=NULL,cpu_start=NULL,pool_start=?,changed_ms=? WHERE id=? AND agent=?
        AND state='draining' AND charged_to=?",params![cpu,now_ms(),s.id,s.agent,s.group])?==1,"invalid revoke");
    settle(db, s, cpu)?;
    db.execute("UPDATE agents SET phase='resetting' WHERE id=?", [&s.agent])?;
    Ok(())
}

pub fn retire(db: &Connection, sid: &str) -> Result<()> {
    let s = slot(db, sid)?;
    if s.state != "retiring" {
        db.execute(
            "UPDATE slots SET state='retiring',changed_ms=? WHERE id=?",
            params![now_ms(), sid],
        )?;
        if s.group.is_some() {
            db.execute("UPDATE agents SET phase='draining' WHERE id=?", [&s.agent])?;
        }
        audit(
            db,
            "retiring",
            json!({"slot":sid,"agent":s.agent,"group":s.group,"from":s.state}),
        )?;
    }
    Ok(())
}
/// Commit the kernel's last reading before removing its only source. A crash
/// here must leave the reservation charged and the final interval recoverable.
pub fn checkpoint_cpu(db: &Connection, sid: &str, cpu: u64) -> Result<()> {
    ensure!(
        db.execute(
            "UPDATE slots SET final_cpu=?1 WHERE id=?2 AND state='retiring'
             AND (final_cpu IS NULL OR final_cpu<=?1)",
            params![cpu, sid]
        )? == 1,
        "final meter regressed or slot is live"
    );
    Ok(())
}

pub fn destroyed(db: &Connection, sid: &str) -> Result<()> {
    let s = slot(db, sid)?;
    ensure!(s.state == "retiring", "teardown without retirement");
    if s.group.is_none() {
        pool_usage(db, &s, s.final_cpu)?;
    }
    settle(db, &s, s.final_cpu)?;
    db.execute("DELETE FROM slots WHERE id=?", [sid])?;
    db.execute("UPDATE agents SET phase='destroyed' WHERE id=?", [&s.agent])?;
    audit(
        db,
        "destroyed",
        json!({"slot":sid,"group":s.group,"agent":s.agent,"reserved_mib":s.reserved_mib}),
    )
}

pub fn expires(db: &Connection, agent: &str) -> Result<i64> {
    Ok(
        db.query_row("SELECT expires_ms FROM agents WHERE id=?", [agent], |r| {
            r.get(0)
        })?,
    )
}

pub fn current(db: &Connection, gid: &str, agent: &str) -> Result<Slot> {
    let slot = find_lease(db, gid, agent)?;
    if expires(db, agent)? <= now_ms() {
        return Err(Error::stale().into());
    }
    Ok(slot)
}

pub fn stop_target(db: &Connection, owner: &str, gid: &str, agent: &str) -> Result<Option<Slot>> {
    group(db, owner, gid, false)?;
    let phase = db
        .query_row(
            "SELECT phase FROM agents WHERE id=? AND gid=?",
            params![agent, gid],
            |r| r.get::<_, String>(0),
        )
        .optional()?
        .ok_or_else(Error::stale)?;
    match phase.as_str() {
        "leased" => Ok(Some(find_lease(db, gid, agent)?)),
        "draining" | "binding" => Err(pending().into()),
        _ => Ok(None),
    }
}
pub fn pending() -> Error {
    Error::new("CleanupPending", "release has not been confirmed")
}

pub fn start_delete(db: &Connection, owner: &str, gid: &str, force: bool) -> Result<()> {
    let g = group(db, owner, gid, false)?;
    if !force && usage(db, gid)?.0 > 0 {
        return Err(Error::conflict("group has live agents").into());
    }
    if g["state"] == "open" {
        db.execute("UPDATE groups SET state='deleting' WHERE id=?", [gid])?;
        audit(db, "deleting", json!({"group":gid}))?;
    }
    Ok(())
}

pub fn finish_deletes(db: &Connection) -> Result<()> {
    // Revocation transfers the charge to the host before the guest has been
    // reset. Wait for a terminal receipt, without following an old VM into a
    // different group's new lease.
    let mut stmt = db.prepare(
        "SELECT id FROM groups WHERE state='deleting' AND NOT EXISTS
        (SELECT 1 FROM slots WHERE charged_to=groups.id) AND NOT EXISTS
        (SELECT 1 FROM agents WHERE gid=groups.id AND phase NOT IN ('reset_verified','destroyed'))",
    )?;
    let ids = stmt
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for gid in ids {
        db.execute("DELETE FROM artifacts WHERE gid=?", [&gid])?;
        db.execute("DELETE FROM workspaces WHERE gid=?", [&gid])?;
        db.execute("DELETE FROM volumes WHERE gid=?", [&gid])?;
        db.execute("DELETE FROM volume_blocks WHERE gid=?", [&gid])?;
        db.execute("UPDATE groups SET state='deleted' WHERE id=?", [&gid])?;
        audit(db, "deleted", json!({"group":gid}))?;
    }
    Ok(())
}

pub fn deleted(db: &Connection, owner: &str, gid: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS (SELECT 1 FROM groups WHERE id=? AND owner=? AND state='deleted')",
        params![gid, owner],
        |r| r.get(0),
    )?)
}
pub fn is_deleting(db: &Connection, gid: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT state='deleting' FROM groups WHERE id=?",
        [gid],
        |r| r.get(0),
    )?)
}

pub fn print_audit(state: &Path, mut after: u64) -> Result<()> {
    use std::io::Write;
    let conn = Connection::open_with_flags(
        state.join("ledger.sqlite"),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?;
    conn.execute_batch("PRAGMA trusted_schema=OFF;")?;
    let end: u64 = conn.query_row("SELECT coalesce(max(seq),0) FROM audit", [], |r| r.get(0))?;
    let mut stmt = conn.prepare(
        "SELECT seq,ts_ms,kind,details FROM audit WHERE seq>? AND seq<=? ORDER BY seq LIMIT 128",
    )?;
    let mut out = std::io::stdout().lock();
    while after < end {
        // A slow reader must not pin a WAL snapshot for the entire export.
        let mut page = Vec::new();
        {
            let mut rows = stmt.query([after, end])?;
            while let Some(row) = rows.next()? {
                let details: Value = serde_json::from_str(&row.get::<_, String>(3)?)?;
                after = row.get(0)?;
                writeln!(
                    page,
                    "{}",
                    json!({"seq":after,"ts_ms":row.get::<_,i64>(1)?,
                        "kind":row.get::<_,String>(2)?,"details":details})
                )?;
            }
        }
        ensure!(!page.is_empty(), "audit tail changed during export");
        out.write_all(&page)?;
    }
    Ok(())
}

fn pool_usage(db: &Connection, s: &Slot, cpu: Option<u64>) -> Result<()> {
    let delta = s.pool_start.zip(cpu).and_then(|(a, b)| b.checked_sub(a));
    audit(
        db,
        "pool_cpu",
        json!({"slot":s.id,"cpu_start":s.pool_start,"cpu_end":cpu,"cpu_us":delta}),
    )
}

/// An active batch and its success receipt are committed together. A previous
/// writer without a receipt could not have authorized any user execution.
pub fn fail_interrupted_admissions(db: &Connection) -> Result<()> {
    let response = Response::Error(Error::new(
        "IsolationUnavailable",
        "uncommitted batch interrupted by restart",
    ));
    let count = db.execute(
        "UPDATE requests SET reply=? WHERE admitting=1 AND reply IS NULL",
        [serde_json::to_string(&response)?],
    )?;
    if count > 0 {
        audit(db, "interrupted_admissions", json!({"count":count}))?;
    }
    Ok(())
}

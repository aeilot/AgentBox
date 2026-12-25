//! Transaction and fault tests do not require a hypervisor.
use super::{config, now_ms, store::*, vm::Proof};
use agentbox::protocol::{Command, Error, Profile, Response, Warm, id};
use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::json;
use tempfile::{TempDir, tempdir};

fn database() -> Result<(TempDir, Store)> {
    let tmp = tempdir()?;
    std::fs::create_dir(tmp.path().join("slots"))?;
    let store = Store::open(&tmp.path().join("ledger.sqlite"))?;
    Ok((tmp, store))
}

#[test]
fn migrate_live_v1_inventory_once() -> Result<()> {
    let tmp = tempdir()?;
    let path = tmp.path().join("ledger.sqlite");
    let db = Connection::open(&path)?;
    db.execute_batch(
        "CREATE TABLE slots (
            id TEXT PRIMARY KEY, state TEXT NOT NULL, charged_to TEXT, agent TEXT UNIQUE,
            reusable INTEGER NOT NULL, generation INTEGER NOT NULL DEFAULT 0, proof TEXT,
            cpu_start INTEGER, pool_start INTEGER DEFAULT 0, reserved_mib INTEGER NOT NULL,
            policy TEXT NOT NULL, changed_ms INTEGER NOT NULL
         ) STRICT;
         INSERT INTO slots(id,state,reusable,reserved_mib,policy,changed_ms)
         VALUES('old','preparing',1,768,'previous',10), ('private','preparing',0,768,'previous',11);
         PRAGMA user_version=1;",
    )?;
    drop(db);
    for _ in 0..2 {
        Store::open(&path)?.read(|db| {
            let version: u32 = db.query_row("PRAGMA user_version", [], |r| r.get(0))?;
            assert_eq!(version, 7);
            let old = slot(db, "old")?;
            assert!(old.pooled && old.reusable);
            assert_eq!(old.policy, "previous");
            assert!(!slot(db, "private")?.pooled);
            assert_eq!(slots(db)?.len(), 2);
            Ok(())
        })?;
    }
    Ok(())
}

#[test]
fn migrate_objects_and_preserve_budget_on_retries_and_rollbacks() -> Result<()> {
    use crate::artifacts::{check_total, get, list, put, remove};
    let (temp, store) = database()?;
    let path = temp.path().join("ledger.sqlite");
    let (a, b) = store.write(|db| {
        let a = new_group(db, "a")?;
        let b = new_group(db, "b")?;
        // Model the previous schema with data and no derived accounting.
        db.execute_batch(
            "DROP TRIGGER artifact_insert; DROP TRIGGER artifact_resize;
            DROP TRIGGER artifact_delete; DROP TABLE artifact_usage; PRAGMA user_version=2;",
        )?;
        db.execute(
            "INSERT INTO artifacts VALUES(?,?,?)",
            params![a, "old", b"data"],
        )?;
        Ok((a, b))
    })?;
    drop(store);
    let store = Store::open(&path)?;
    store.write(|db| {
        assert_eq!(check_total(db)?, 4);
        assert_eq!(get(db, &a, "old")?, b"data");
        put(db, &b, "other", b"abc", 7)?;
        let full = put(db, &a, "new", b"x", 7).unwrap_err();
        assert_eq!(
            full.downcast_ref::<Error>().unwrap().code,
            "StorageCapacityExceeded"
        );
        put(db, &a, "old", b"XY", 1)?;
        put(db, &b, "other", b"ABC", 1)?;
        assert!(put(db, &a, "old", b"XYZ", 1).is_err());
        assert_eq!(
            list(db, &a)?,
            json!({"artifacts":[{"key":"old","bytes":2}]})
        );
        assert_eq!(check_total(db)?, 5);
        Ok(())
    })?;
    let rolled_back: Result<()> = store.write(|db| {
        remove(db, &a, "old")?;
        put(db, &b, "other", b"z", 7)?;
        assert_eq!(check_total(db)?, 1);
        anyhow::bail!("test rollback")
    });
    assert!(rolled_back.is_err());
    let key = Key::new(
        "a",
        &Command::Remove {
            group: a.clone(),
            key: "old".into(),
        },
        "one",
    )?;
    let delete = || {
        store
            .local(&key, |db| remove(db, &a, "old"))?
            .result()
            .map_err(anyhow::Error::from)
    };
    assert_eq!(store.read(check_total)?, 5);
    assert_eq!(delete()?, json!({"removed":true}));
    store.write(|db| put(db, &a, "old", b"new", 7))?;
    assert_eq!(delete()?, json!({"removed":true}));
    store.write(|db| {
        assert_eq!(get(db, &a, "old")?, b"new");
        assert_eq!(remove(db, &a, "missing")?, json!({"removed":false}));
        start_delete(db, "a", &a, false)?;
        finish_deletes(db)?;
        assert_eq!(check_total(db)?, 3);
        Ok(())
    })?;
    drop(store);
    assert_eq!(Store::open(&path)?.read(check_total)?, 3);
    Connection::open(&path)?.execute("UPDATE artifact_usage SET bytes=0", [])?;
    assert!(Store::open(&path).is_err());
    assert!(crate::inspect::inspect(temp.path()).is_err());
    Ok(())
}

#[test]
fn object_limits_allow_exact_boundaries_and_overwrites() -> Result<()> {
    use crate::artifacts::{GROUP_BYTES, GROUP_OBJECTS, check_total, list, put};
    use agentbox::protocol::{MAX_ARTIFACT, MAX_FRAME};
    let (_tmp, store) = database()?;
    store.write(|db| {
        let gid = new_group(db, "a")?;
        let payload = vec![0; MAX_ARTIFACT];
        let count = GROUP_BYTES / MAX_ARTIFACT as u64;
        for index in 0..GROUP_OBJECTS {
            let data = if index < count {
                payload.as_slice()
            } else {
                &[]
            };
            put(db, &gid, &format!("{index:096}"), data, GROUP_BYTES * 2)?;
        }
        assert!(serde_json::to_vec(&list(db, &gid)?)?.len() < MAX_FRAME);
        assert!(put(db, &gid, "one-too-many", b"", GROUP_BYTES * 2).is_err());
        assert!(put(db, &gid, &format!("{count:096}"), b"+", GROUP_BYTES * 2).is_err());
        assert!(
            put(
                db,
                &gid,
                &format!("{:096}", 0),
                &vec![0; MAX_ARTIFACT + 1],
                GROUP_BYTES * 2
            )
            .is_err()
        );
        put(db, &gid, &format!("{:096}", 0), b"smaller", GROUP_BYTES)?;
        assert_eq!(check_total(db)?, GROUP_BYTES - MAX_ARTIFACT as u64 + 7);
        Ok(())
    })
}

#[test]
fn refuse_partial_or_misclassified_boot_proof() -> Result<()> {
    let (_tmp, store) = database()?;
    store.write(|db| {
        assert!(add_slot(db, false, true, "policy", 768, 1).is_err());
        let fresh = add_slot(db, true, false, "policy", 768, 1)?;
        let snap = add_slot(db, true, true, "policy", 768, 1)?;
        let mut p = proof(42);
        assert!(ready(db, &fresh.id, &p).is_err());
        p.baseline_sha256 = Some("g".repeat(64));
        assert!(ready(db, &snap.id, &p).is_err());
        p.baseline_sha256 = None;
        assert!(ready(db, &snap.id, &p).is_err());
        p.verification = "truncated".into();
        assert!(ready(db, &fresh.id, &p).is_err());
        assert!(slots(db)?.iter().all(|s| s.state == "preparing"));
        Ok(())
    })
}
fn new_group(db: &Connection, owner: &str) -> Result<String> {
    let g = create(db, owner, "project", 3, 2304)?;
    Ok(g["id"].as_str().unwrap().into())
}
fn proof(pid: u32) -> Proof {
    Proof {
        vm_pid: pid,
        boot_id: id(),
        generation: 0,
        verification: id(),
        guest_identity: id(),
        baseline_sha256: Some(id().repeat(2)),
    }
}
fn prepared(db: &Connection, pid: u32) -> Result<Slot> {
    let s = add_slot(db, true, true, "policy", 768, 1)?;
    ready(db, &s.id, &proof(pid))?;
    slot(db, &s.id)
}
fn intent(gid: &str) -> Result<Key> {
    Key::new(
        "owner",
        &Command::Spawn {
            group: gid.into(),
            profile: Profile::microvm("image"),
            names: vec!["coder".into()],
            warm: Warm::Prefer,
            lease_s: 60,
            timeout_s: 30,
        },
        "batch",
    )
}
fn status(e: anyhow::Error) -> String {
    e.downcast::<Error>().unwrap().code
}

#[test]
fn rollback_on_third_binding_failure() -> Result<()> {
    let (_tmp, store) = database()?;
    let (gid, mut candidates) = store.write(|db| {
        let mut v = Vec::new();
        for n in 11..14 {
            v.push((prepared(db, n)?, Some(10)))
        }
        Ok((new_group(db, "owner")?, v))
    })?;
    candidates[2].0.generation += 1;
    let result = store.write(|db| {
        bind(
            db,
            &gid,
            "batch",
            &["a".into(), "b".into(), "c".into()],
            &candidates,
        )
    });
    assert!(result.is_err());
    store.read(|db| {
        assert_eq!(usage(db, &gid)?, (0, 0));
        assert!(
            slots(db)?
                .iter()
                .all(|s| s.state == "ready" && s.agent.is_none())
        );
        assert_eq!(
            db.query_row("SELECT COUNT(*) FROM agents", [], |r| r.get::<_, u32>(0))?,
            0
        );
        assert_eq!(
            db.query_row("SELECT COUNT(*) FROM audit WHERE kind='bind'", [], |r| r
                .get::<_, u32>(0))?,
            0
        );
        Ok(())
    })
}

#[test]
fn stale_proofs_and_replayed_release_do_not_change_the_new_payer() -> Result<()> {
    let (_tmp, store) = database()?;
    let (gid, old, agent) = store.write(|db| {
        let gid = new_group(db, "owner")?;
        let s = prepared(db, 43)?;
        let key = intent(&gid)?;
        key.begin(db)?;
        let bindings = bind(
            db,
            &gid,
            &key.id,
            &["coder".into()],
            &[(s.clone(), Some(45))],
        )?;
        activate(db, &key, &gid, &bindings, now_ms() + 60000, None)?;
        draining(db, &slot(db, &s.id)?)?;
        let old = slot(db, &s.id)?;
        revoked(db, &old, Some(173))?;
        assert_eq!(usage(db, &gid)?, (0, 0));
        assert_eq!(freezing(db, &gid)?, 1);
        assert!(report(db, &gid, "batch")?.is_none());
        Ok((gid, old, bindings[0].agent.clone()))
    })?;
    let before = old.proof.clone().unwrap();
    let mut next = before.clone();
    next.generation += 1;
    next.guest_identity = id();
    next.verification = id();
    for bad in [
        before.clone(),
        Proof {
            verification: before.verification.clone(),
            ..next.clone()
        },
        Proof {
            guest_identity: before.guest_identity.clone(),
            ..next.clone()
        },
        Proof {
            boot_id: id(),
            ..next.clone()
        },
        Proof {
            vm_pid: 1000,
            ..next.clone()
        },
        Proof {
            generation: 99,
            ..next.clone()
        },
        Proof {
            baseline_sha256: None,
            ..next.clone()
        },
        Proof {
            baseline_sha256: Some(id().repeat(2)),
            ..next.clone()
        },
    ] {
        assert!(store.write(|db| ready(db, &old.id, &bad)).is_err());
    }
    let new_owner = store.write(|db| {
        ready(db, &old.id, &next)?;
        let g = new_group(db, "other")?;
        bind(
            db,
            &g,
            "next",
            &["a".into()],
            &[(slot(db, &old.id)?, Some(211))],
        )?;
        Ok(g)
    })?;
    assert!(store.write(|db| revoked(db, &old, Some(190))).is_err());
    assert!(store.write(|db| ready(db, &old.id, &next)).is_err());
    store.read(|db| {
        assert!(stop_target(db, "owner", &gid, &agent)?.is_none());
        assert_eq!(usage(db, &new_owner)?, (1, 768));
        assert_eq!(
            report(db, &gid, "batch")?.unwrap(),
            json!({"reset_verified":1,"destroyed":0})
        );
        let cpu = db.query_row("SELECT cpu_us FROM groups WHERE id=?", [gid], |row| {
            row.get::<_, u64>(0)
        })?;
        let pool = db.query_row(
            "SELECT sum(json_extract(details,'$.cpu_us')) FROM audit WHERE kind='pool_cpu'",
            [],
            |r| r.get::<_, u64>(0),
        )?;
        assert_eq!((cpu, pool, cpu + pool), (128, 83, 211));
        Ok(())
    })
}

#[test]
fn deletion_waits_for_a_terminal_reset_or_confirmed_destruction() -> Result<()> {
    for successful in [true, false] {
        let (_tmp, store) = database()?;
        let (gid, slot_id) = store.write(|db| {
            let gid = new_group(db, "alice")?;
            let s = prepared(db, 41)?;
            crate::artifacts::put(db, &gid, "keep", b"private", 1024)?;
            bind(db, &gid, "batch", &["one".into()], &[(s.clone(), Some(11))])?;
            draining(db, &slot(db, &s.id)?)?;
            revoked(db, &slot(db, &s.id)?, Some(15))?;
            assert_eq!(usage(db, &gid)?, (0, 0));
            start_delete(db, "alice", &gid, false)?;
            finish_deletes(db)?;
            assert!(is_deleting(db, &gid)?);
            Ok((gid, s.id))
        })?;
        store.write(|db| {
            if successful {
                let mut proof = slot(db, &slot_id)?.proof.unwrap();
                proof.generation += 1;
                proof.guest_identity = id();
                proof.verification = id();
                ready(db, &slot_id, &proof)?;
                let next = new_group(db, "bob")?;
                bind(
                    db,
                    &next,
                    "next",
                    &["two".into()],
                    &[(slot(db, &slot_id)?, Some(18))],
                )?;
                finish_deletes(db)?;
                assert_eq!(usage(db, &next)?, (1, 768));
            } else {
                retire(db, &slot_id)?;
                finish_deletes(db)?;
                assert!(is_deleting(db, &gid)?);
                checkpoint_cpu(db, &slot_id, 18)?;
                destroyed(db, &slot_id)?;
                finish_deletes(db)?;
            }
            assert!(deleted(db, "alice", &gid)?);
            assert!(crate::artifacts::get(db, &gid, "keep").is_err());
            Ok(())
        })?;
    }
    Ok(())
}

#[test]
fn interrupted_teardown_keeps_the_last_kernel_counter_once() -> Result<()> {
    let (tmp, store) = database()?;
    let (gid, sid) = store.write(|db| {
        let gid = new_group(db, "owner")?;
        let s = prepared(db, 31)?;
        bind(db, &gid, "batch", &["one".into()], &[(s.clone(), Some(11))])?;
        assert!(checkpoint_cpu(db, &s.id, 20).is_err());
        retire(db, &s.id)?;
        checkpoint_cpu(db, &s.id, 23)?;
        assert!(checkpoint_cpu(db, &s.id, 22).is_err());
        assert_eq!(usage(db, &gid)?, (1, 768));
        Ok((gid, s.id))
    })?;
    drop(store);
    let store = Store::open(&tmp.path().join("ledger.sqlite"))?;
    store.write(|db| {
        assert_eq!(slot(db, &sid)?.final_cpu, Some(23));
        assert!(report(db, &gid, "batch")?.is_none());
        destroyed(db, &sid)?;
        assert!(destroyed(db, &sid).is_err());
        assert_eq!(usage(db, &gid)?, (0, 0));
        Ok(())
    })?;
    let after = super::inspect::inspect(tmp.path())?;
    assert_eq!(
        after["settled_cpu_us"],
        json!({"groups":12,"pool":11,"unknown_intervals":0})
    );
    Ok(())
}

#[test]
fn quarantine_holds_capacity_until_confirmed_destruction() -> Result<()> {
    let (_tmp, store) = database()?;
    store.write(|db| {
        let gid = new_group(db, "owner")?;
        let s = prepared(db, 31)?;
        bind(db, &gid, "batch", &["one".into()], &[(s.clone(), Some(11))])?;
        retire(db, &s.id)?;
        retire(db, &s.id)?;
        assert_eq!(usage(db, &gid)?, (1, 768));
        assert!(report(db, &gid, "batch")?.is_none());
        assert_eq!(
            status(resize(db, "owner", &gid, 1, None, Some(767)).unwrap_err()),
            "CapacityExceeded"
        );
        start_delete(db, "owner", &gid, true)?;
        finish_deletes(db)?;
        assert!(!deleted(db, "owner", &gid)?);
        destroyed(db, &s.id)?;
        assert!(destroyed(db, &s.id).is_err());
        assert_eq!(usage(db, &gid)?, (0, 0));
        assert_eq!(report(db, &gid, "batch")?.unwrap()["destroyed"], 1);
        assert!(
            !db.query_row("SELECT complete FROM groups WHERE id=?", [&gid], |r| r
                .get::<_, bool>(0))?
        );
        finish_deletes(db)?;
        assert!(deleted(db, "owner", &gid)?);
        Ok(())
    })
}

#[test]
fn full_ledger_rolls_back_revocation_and_keeps_the_reservation() -> Result<()> {
    let (tmp, store) = database()?;
    let (gid, draining_slot) = store.write(|db| {
        let gid = new_group(db, "owner")?;
        let s = prepared(db, 55)?;
        let key = intent(&gid)?;
        key.begin(db)?;
        let batch = bind(
            db,
            &gid,
            &key.id,
            &["coder".into()],
            &[(s.clone(), Some(12))],
        )?;
        activate(db, &key, &gid, &batch, now_ms() + 60000, None)?;
        draining(db, &slot(db, &s.id)?)?;
        Ok((gid, slot(db, &s.id)?))
    })?;
    // Trigger SQLite's actual SQLITE_FULL path without filling the host disk.
    store.read(|db| {
        let pages: u32 = db.query_row("PRAGMA page_count", [], |row| row.get(0))?;
        let cap: u32 = db.query_row(&format!("PRAGMA max_page_count={pages}"), [], |r| r.get(0))?;
        assert_eq!(cap, pages);
        Ok(())
    })?;
    let error = store
        .write(|db| {
            revoked(db, &draining_slot, Some(21))?;
            audit(db, "pressure", json!({"payload":"x".repeat(256 * 1024)}))
        })
        .unwrap_err();
    assert_eq!(
        error
            .downcast_ref::<rusqlite::Error>()
            .and_then(rusqlite::Error::sqlite_error_code),
        Some(rusqlite::ErrorCode::DiskFull)
    );
    drop(store);
    let path = tmp.path().join("ledger.sqlite");
    let store = Store::open(&path)?;
    let before = super::inspect::inspect(tmp.path())?;
    assert_eq!(before["groups_mib"], 768);
    assert_eq!(before["pool_mib"], 0);
    assert_eq!(before["settled_cpu_us"]["groups"], 0);
    store.write(|db| {
        assert_eq!(slot(db, &draining_slot.id)?.state, "draining");
        assert!(report(db, &gid, "batch")?.is_none());
        retire(db, &draining_slot.id)?;
        checkpoint_cpu(db, &draining_slot.id, 27)?;
        destroyed(db, &draining_slot.id)?;
        Ok(())
    })?;
    let after = super::inspect::inspect(tmp.path())?;
    assert_eq!(after["reserved_mib"], 0);
    assert_eq!(after["settled_cpu_us"]["groups"], 15);
    assert_eq!(after["destroyed"], 1);
    Ok(())
}

#[test]
fn ledger_recovers_without_replaying_streams() -> Result<()> {
    let (tmp, store) = database()?;
    let gid = store.write(|db| new_group(db, "owner"))?;
    let batch = intent(&gid)?;
    let cmd = Command::Exec {
        group: gid.clone(),
        agent: id(),
        argv: vec!["id".into()],
        timeout_s: 5,
    };
    let run = Key::new("owner", &cmd, "once")?;
    store.write(|db| {
        batch.begin(db)?;
        run.begin(db)?;
        crate::artifacts::put(db, &gid, "source", b"keep", 1024)?;
        Ok(())
    })?;
    drop(store);
    let store = Store::open(&tmp.path().join("ledger.sqlite"))?;
    store.write(|db| {
        fail_interrupted_admissions(db)?;
        fail_interrupted_admissions(db)?;
        assert_eq!(
            batch.cached(db)?.unwrap().result().unwrap_err().code,
            "IsolationUnavailable"
        );
        assert_eq!(status(run.cached(db).unwrap_err()), "OutcomeUnknown");
        assert_eq!(crate::artifacts::get(db, &gid, "source")?, b"keep");
        assert_eq!(
            status(group(db, "stranger", &gid, true).unwrap_err()),
            "NotFound"
        );
        Ok(())
    })
}

#[test]
fn keys_are_scoped_to_subject_object_and_request_body() -> Result<()> {
    let (_tmp, store) = database()?;
    let cmd = Command::Create {
        name: "project".into(),
        cpu: 3,
        memory_mib: 2304,
    };
    let key = Key::new("owner", &cmd, "create")?;
    let first = store
        .local(&key, |db| create(db, "owner", "project", 3, 2304))?
        .result()?;
    assert_eq!(
        first,
        store
            .local(&key, |_| panic!("must never run twice"))?
            .result()?
    );
    let other = Key::new("other", &cmd, "create")?;
    assert!(matches!(
        store.local(&other, |db| create(db, "other", "project", 3, 2304))?,
        Response::Ok(_)
    ));
    let conflict = Key::new(
        "owner",
        &Command::Create {
            name: "changed".into(),
            cpu: 1,
            memory_mib: 1,
        },
        "create",
    )?;
    assert_eq!(
        status(store.local(&conflict, |_| unreachable!()).unwrap_err()),
        "Conflict"
    );
    Ok(())
}

#[test]
fn maintenance_cannot_weaken_a_pause_or_reopen_a_live_pool() -> Result<()> {
    use config::{PoolAction::*, change_pool, pool_draining, pool_paused};
    use std::os::unix::fs::PermissionsExt;
    let (dir, db) = database()?;
    let root = dir.path();
    std::fs::set_permissions(root, std::fs::Permissions::from_mode(0o700))?;
    let slot = db.write(|db| add_slot(db, true, false, "policy", 768, 1))?;
    assert_eq!(db.read(pool_epoch)?, 0);
    change_pool(root, Drain)?;
    assert!(pool_draining(root) && !pool_paused(root));
    change_pool(root, Pause)?;
    change_pool(root, Drain)?;
    assert!(pool_paused(root));
    assert!(change_pool(root, Resume).is_err());
    assert!(pool_paused(root));
    assert_eq!(db.read(pool_epoch)?, 0);
    db.write(|db| {
        retire(db, &slot.id)?;
        destroyed(db, &slot.id)?;
        add_slot(db, false, false, "policy", 768, 1)?;
        Ok(())
    })?;
    change_pool(root, Resume)?;
    assert!(!pool_draining(root) && !pool_paused(root));
    let epoch = db.read(pool_epoch)?;
    assert!(epoch > 0);
    change_pool(root, Resume)?;
    assert_eq!(db.read(pool_epoch)?, epoch);
    drop(db);
    let reopened = Store::open(&root.join("ledger.sqlite"))?;
    assert_eq!(reopened.read(pool_epoch)?, epoch);
    Ok(())
}

#[test]
fn reset_fault_survives_a_restart_until_confirmed_empty_and_resumed() -> Result<()> {
    use config::{PoolAction::Resume, change_pool};
    use std::os::unix::fs::PermissionsExt;
    let (dir, db) = database()?;
    let root = dir.path();
    std::fs::set_permissions(root, std::fs::Permissions::from_mode(0o700))?;
    let slot = db.write(|db| add_slot(db, true, true, "policy", 768, 1))?;
    // No partial fault can be published by a rolled-back quarantine.
    let rollback: Result<()> = db.write(|db| {
        audit(db, "pool_reset_fault", json!({"quarantine_seq":1}))?;
        anyhow::bail!("rollback");
    });
    assert!(rollback.is_err());
    assert_eq!(db.read(pool_epoch)?, 0);
    db.write(|db| {
        audit(db, "pool_reset_fault", json!({"quarantine_seq":1}))?;
        for _ in 0..1001 {
            audit(db, "pool_cpu", json!({"cpu_us":0}))?;
        }
        Ok(())
    })?;
    assert_eq!(status(db.read(pool_epoch).unwrap_err()), "PermissionDenied");
    assert!(crate::inspect::reset_blocked(root)?);
    drop(db);
    let db = Store::open(&root.join("ledger.sqlite"))?;
    let blocked = db.read(pool_gate)?;
    assert!(blocked.blocked);
    assert!(change_pool(root, Resume).is_err());
    assert_eq!(db.read(pool_gate)?.seq, blocked.seq);
    db.write(|db| {
        retire(db, &slot.id)?;
        destroyed(db, &slot.id)
    })?;
    change_pool(root, Resume)?;
    assert!(!crate::inspect::reset_blocked(root)?);
    let next = db.read(pool_epoch)?;
    assert!(next > blocked.seq);
    change_pool(root, Resume)?;
    assert_eq!(db.read(pool_epoch)?, next);
    Ok(())
}

#[test]
fn only_single_use_pools_refill_when_a_lease_starts() {
    let refills = |target, max_resets| config::Pool { target, max_resets }.refills_on_claim();
    assert!(refills(1, 0));
    // A snapshot VM normally returns. Another one would exceed the target.
    assert!(!refills(1, 1000));
    assert!(!refills(0, 1000));
    assert!(!refills(0, 0));
}

#[test]
fn changing_host_strategy_does_not_upgrade_existing_grants() -> Result<()> {
    let mut identity: config::Identity =
        serde_json::from_str(r#"{"principal":"team","global":true}"#)?;
    let single_use = config::Pool {
        target: 3,
        max_resets: 0,
    };
    let snapshots = config::Pool {
        target: 3,
        max_resets: 1000,
    };
    assert!(identity.allows(single_use));
    assert!(!identity.allows(snapshots));
    identity.snapshot = true;
    assert!(identity.allows(single_use) && identity.allows(snapshots));
    identity.global = false;
    assert!(!identity.allows(single_use) && !identity.allows(snapshots));
    Ok(())
}

#[test]
fn credentials_are_private_revocable_and_not_stored_as_plaintext() -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let tmp = tempdir()?;
    let state = tmp.path().join("s");
    let token = tmp.path().join("client");
    config::provision(
        &state,
        config::Identity {
            principal: "owner".into(),
            global: false,
            snapshot: false,
            networks: vec![],
            allow_resource_policy: false,
        },
        &token,
    )?;
    assert_eq!(token.metadata()?.permissions().mode() & 0o777, 0o600);
    let secret = std::fs::read_to_string(&token)?;
    let who = config::authenticate(&state, secret.trim())?;
    assert_eq!(who.principal, "owner");
    assert!(!who.global);
    for item in std::fs::read_dir(state.join("credentials"))? {
        let file = item?.path();
        assert_ne!(file.file_name().unwrap().to_str(), Some(secret.trim()));
        assert!(!std::fs::read_to_string(&file)?.contains(secret.trim()));
        let grant = config::open_grant(&file)?;
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o640))?;
        assert!(config::authenticate(&state, secret.trim()).is_err());
        assert!(config::validate_grant(&grant).is_err());
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600))?;
        let alias = tmp.path().join("alias");
        std::fs::hard_link(&file, &alias)?;
        assert!(config::authenticate(&state, secret.trim()).is_err());
        assert!(config::validate_grant(&grant).is_err());
        std::fs::remove_file(alias)?;
        config::validate_grant(&grant)?;
    }
    config::revoke(&state, &token)?;
    assert!(config::authenticate(&state, secret.trim()).is_err());
    Ok(())
}

#[test]
fn schema_rejects_overlapping_ownership() -> Result<()> {
    let (_tmp, store) = database()?;
    store.write(|db| {
        let gid = new_group(db, "owner")?;
        let s = prepared(db, 111)?;
        let attempt = db.execute(
            "UPDATE slots SET charged_to=? WHERE id=?",
            params![gid, s.id],
        );
        assert!(attempt.is_err());
        assert!(
            db.execute("UPDATE slots SET state='leased' WHERE id=?", [s.id])
                .is_err()
        );
        Ok(())
    })
}

#[test]
fn operator_metrics_contain_only_fixed_series_and_preserve_old_incidents() -> Result<()> {
    let (dir, db) = database()?;
    std::fs::File::create(dir.path().join("writer.lock"))?;
    db.write(|db| {
        audit(
            db,
            "start",
            json!({"capacity":3, "strategy":"snapshot", "warm_target":2,
            "max_resets":1000, "min_free_mib":128, "tag":"omit-me"}),
        )?;
        audit(db, "quarantine", json!({"slot":"omit-me"}))?;
        audit(db, "pool_cpu", json!({"cpu_us":null}))?;
        for _ in 0..1001 {
            audit(db, "pool_cpu", json!({"cpu_us":0}))?;
        }
        add_slot(db, true, true, "omit-me", 768, 1)?;
        add_slot(db, false, false, "omit-me", 768, 1)?;
        Ok(())
    })?;
    let mut snapshot = crate::inspect::pool_status(dir.path())?;
    assert_eq!(snapshot["quarantines_last_1000_events"], 0);
    assert_eq!(snapshot["last_quarantine_seq"], 2);
    assert_eq!(snapshot["last_unknown_cpu_seq"], 3);
    snapshot["oldest_transition_ms"] = json!(1234);
    let output = crate::metrics::render(&snapshot)?;
    assert!(!output.contains("omit-me"));
    assert!(output.contains("agentbox_pool_slots{state=\"ready\"} 0\n"));
    assert!(output.contains("agentbox_pool_slots{state=\"preparing\"} 1\n"));
    assert!(output.contains("agentbox_pool_reserved_bytes{payer=\"pool\"} 805306368\n"));
    assert!(output.contains("agentbox_pool_reserved_vcpus{payer=\"pool\"} 1\n"));
    assert!(output.contains("agentbox_host_reserved_slots 2\n"));
    assert!(output.contains("agentbox_host_reserved_vcpus 2\n"));
    assert!(output.contains("agentbox_host_reserved_bytes 1610612736\n"));
    assert!(output.contains("agentbox_host_capacity_vcpus NaN\n"));
    assert!(output.contains("agentbox_host_memory_available_bytes NaN\n"));
    assert!(output.contains("agentbox_host_volume_stored_bytes 0\n"));
    assert!(output.contains("agentbox_host_volume_budget_bytes NaN\n"));
    assert!(output.contains("agentbox_pool_oldest_transition_seconds 1.234\n"));
    assert!(output.contains("agentbox_host_last_unknown_cpu_sequence 3\n"));
    assert!(output.contains("agentbox_host_writer_locked 0\n"));
    assert!(output.contains("agentbox_host_storage_watermark_inodes 0\n"));
    snapshot["storage_available_inodes"] = json!(null);
    assert!(
        crate::metrics::render(&snapshot)?.contains("agentbox_host_storage_available_inodes NaN\n")
    );
    assert!(output.ends_with('\n'));
    let mut legacy = snapshot.clone();
    legacy["volumes"] = json!(null);
    assert!(crate::metrics::render(&legacy)?.contains("agentbox_host_volume_stored_bytes NaN\n"));
    legacy["volumes"] = json!({"count":0});
    assert!(crate::metrics::render(&legacy).is_err());
    legacy["volumes"] = json!(null);
    legacy["host_memory_mib"] = json!(u64::MAX);
    assert!(crate::metrics::render(&legacy).is_err());
    snapshot["states"]["unknown"] = json!(1);
    assert!(crate::metrics::render(&snapshot).is_err());
    Ok(())
}

#[test]
fn maintenance_has_separate_reserved_inodes_and_rearms_before_reopening() -> Result<()> {
    use config::{PoolAction::*, change_pool, pool_draining, pool_paused, prepare_pool_controls};
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    let (dir, db) = database()?;
    let root = dir.path();
    std::fs::set_permissions(root, std::fs::Permissions::from_mode(0o700))?;
    let pause = root.join("pool.paused.reserve");
    let drain = root.join("pool.draining.reserve");
    prepare_pool_controls(root)?;
    let first = (pause.metadata()?.ino(), drain.metadata()?.ino());
    assert_ne!(first.0, first.1);
    change_pool(root, Drain)?;
    assert_eq!(root.join("pool.draining").metadata()?.ino(), first.1);
    assert!(!drain.exists() && pool_draining(root) && !pool_paused(root));
    prepare_pool_controls(root)?;
    change_pool(root, Pause)?;
    assert_eq!(root.join("pool.paused").metadata()?.ino(), first.0);
    assert!(!pause.exists() && pool_paused(root));
    prepare_pool_controls(root)?;
    assert!(pool_paused(root) && !pause.exists() && !drain.exists());
    std::fs::create_dir(&pause)?;
    assert!(change_pool(root, Resume).is_err());
    assert!(pool_paused(root) && pool_draining(root));
    assert_eq!(db.read(pool_epoch)?, 0);
    std::fs::remove_dir(&pause)?;
    change_pool(root, Resume)?;
    assert!(!pool_paused(root) && !pool_draining(root));
    assert!(pause.is_file() && drain.is_file());
    assert!(db.read(pool_epoch)? > 0);
    Ok(())
}

#[test]
fn low_space_observes_each_reported_resource_independently() {
    let mut free = config::Space {
        mib: 128,
        inodes: Some(52),
    };
    assert!(!free.low(128, 52));
    free.inodes = Some(51);
    assert!(free.low(128, 52));
    free.inodes = None;
    assert!(!free.low(128, 52));
    free.mib = 127;
    assert!(free.low(128, 52));
}

#[test]
fn reboot_cleanup_refuses_live_ownership_and_ignores_an_old_pid() -> Result<()> {
    use super::{host::discard_previous_boot, limits::Leaf};
    let (tmp, store) = database()?;
    let mut s = store.write(|db| prepared(db, 77))?;
    let slots = tmp.path().join("slots");
    let dir = slots.join(&s.id);
    std::fs::create_dir_all(dir.join("vmm"))?;
    // A number from a previous kernel may already identify a current process.
    std::fs::write(dir.join("vmm/vmm.pid"), std::process::id().to_string())?;
    let lock = std::fs::File::create_new(dir.join("alive.lock"))?;
    lock.try_lock()?;
    assert!(discard_previous_boot(&slots, &s, None).is_err());
    assert!(dir.exists());
    drop(lock);
    let leaf = Leaf::new(tmp.path(), &s.id, s.reserved_mib, s.vcpus);
    std::fs::create_dir(&leaf.dir)?;
    assert!(discard_previous_boot(&slots, &s, Some(leaf.clone())).is_err());
    assert!(dir.exists());
    std::fs::remove_dir(&leaf.dir)?;
    discard_previous_boot(&slots, &s, Some(leaf.clone()))?;
    assert!(!dir.exists());
    discard_previous_boot(&slots, &s, Some(leaf))?;
    s.id = "not-a-reservation".into();
    assert!(discard_previous_boot(&slots, &s, None).is_err());
    Ok(())
}

#[test]
fn lost_kernel_meter_retains_the_previously_measured_subtotal_only() -> Result<()> {
    let (tmp, store) = database()?;
    store.write(|db| {
        let gid = new_group(db, "owner")?;
        for (batch, final_cpu) in [("first", Some(30)), ("second", None)] {
            let s = prepared(db, 42)?;
            bind(db, &gid, batch, &["agent".into()], &[(s.clone(), Some(10))])?;
            retire(db, &s.id)?;
            if let Some(cpu) = final_cpu {
                checkpoint_cpu(db, &s.id, cpu)?;
            }
            destroyed(db, &s.id)?;
            assert_eq!(usage(db, &gid)?, (0, 0));
        }
        assert_eq!(
            db.query_row(
                "SELECT cpu_us,complete FROM groups WHERE id=?",
                [gid],
                |r| Ok((r.get::<_, u64>(0)?, r.get::<_, bool>(1)?))
            )?,
            (20, false)
        );
        Ok(())
    })?;
    let report = super::inspect::inspect(tmp.path())?;
    assert_eq!(
        report["settled_cpu_us"],
        json!({"groups":20,"pool":20,"unknown_intervals":1})
    );
    Ok(())
}

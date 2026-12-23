//! Transaction and fault tests do not require a hypervisor.
use super::{config, now_ms, store::*, vm::Proof};
use agentbox::protocol::{Command, Error, Profile, Response, Warm, id};
use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::json;
use tempfile::{TempDir, tempdir};

fn database() -> Result<(TempDir, Store)> {
    let tmp = tempdir()?;
    let store = Store::open(&tmp.path().join("ledger.sqlite"))?;
    Ok((tmp, store))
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
        baseline_sha256: Some(id()),
    }
}
fn prepared(db: &Connection, pid: u32) -> Result<Slot> {
    let s = add_slot(db, true, "policy", 768)?;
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
        activate(db, &key, &gid, &bindings, now_ms() + 60000)?;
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
            put(db, &gid, "keep", b"private")?;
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
                destroyed(db, &slot_id, Some(18))?;
                finish_deletes(db)?;
            }
            assert!(deleted(db, "alice", &gid)?);
            assert!(artifact(db, &gid, "keep").is_err());
            Ok(())
        })?;
    }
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
        destroyed(db, &s.id, None)?;
        assert!(destroyed(db, &s.id, None).is_err());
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
        activate(db, &key, &gid, &batch, now_ms() + 60000)?;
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
        destroyed(db, &draining_slot.id, Some(27))?;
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
        put(db, &gid, "source", b"keep")?;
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
        assert_eq!(artifact(db, &gid, "source")?, b"keep");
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
        assert!(!std::fs::read_to_string(file)?.contains(secret.trim()));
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

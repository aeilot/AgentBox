use crate::{
    admission::Batch,
    artifacts,
    config::Identity,
    runtime::Runtime,
    shim::{self, Control},
    store::{self, Key},
};
use agentbox::protocol::{self as wire, Command::*, Error, Response, Reuse};
use anyhow::Result;
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::json;
use std::{sync::Arc, time::Duration};
use tokio::{
    net::UnixStream,
    time::{Instant, timeout, timeout_at},
};

impl Runtime {
    pub(crate) async fn until<T>(
        &self,
        secs: u32,
        mut read: impl FnMut() -> Result<Option<T>>,
    ) -> Result<T> {
        let end = Instant::now() + Duration::from_secs(secs.into());
        loop {
            let changed = self.changed.notified();
            if let Some(answer) = read()? {
                return Ok(answer);
            }
            if timeout_at(end, changed).await.is_err() {
                return Err(store::pending().into());
            }
        }
    }
    async fn stop(
        self: &Arc<Self>,
        owner: &str,
        gid: &str,
        agent: &str,
        key: &Key,
    ) -> Result<Response> {
        let (cached, slot) = self.db.write(|db| {
            if let Some(cached) = key.resumable(db)? {
                return Ok((Some(cached), None));
            }
            store::group(db, owner, gid, false)?;
            let lease = crate::session::resolve(db, gid, agent)?;
            let target = store::stop_target(db, owner, gid, &lease)?;
            if let Some(s) = &target {
                store::draining(db, s)?;
                return Ok((None, Some(store::slot(db, &s.id)?)));
            }
            Ok((None, None))
        })?;
        if let Some(cached) = cached {
            return Ok(cached);
        }
        let lease = slot
            .as_ref()
            .and_then(|s| s.agent.clone())
            .unwrap_or_else(|| agent.to_owned());
        if let Some(slot) = slot {
            self.release(slot);
        }
        self.until(15, || {
            self.db.write(|db| {
                if let Some(cached) = key.resumable(db)? {
                    return Ok(Some(cached));
                }
                let charged = db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM slots WHERE charged_to=? AND agent=?)",
                    [gid, &lease],
                    |r| r.get::<_, bool>(0),
                )?;
                if charged {
                    return Ok(None);
                }
                let response = Response::Ok(json!({"stopped":true}));
                key.finish(db, &response)?;
                Ok(Some(response))
            })
        })
        .await
    }
    async fn delete(
        self: &Arc<Self>,
        owner: &str,
        gid: &str,
        force: bool,
        key: &Key,
    ) -> Result<Response> {
        let mut drains = Vec::new();
        if let Some(cached) = self.db.write(|db| {
            if let Some(previous) = key.resumable(db)? {
                return Ok(Some(previous));
            }
            if !store::deleted(db, owner, gid)? {
                store::start_delete(db, owner, gid, force)?;
                for s in store::slots(db)?
                    .into_iter()
                    .filter(|s| s.group.as_deref() == Some(gid) && s.state == "leased")
                {
                    store::draining(db, &s)?;
                    drains.push(store::slot(db, &s.id)?);
                }
                store::finish_deletes(db)?;
            }
            Ok(None)
        })? {
            return Ok(cached);
        }
        for s in drains {
            self.release(s);
        }
        self.until(20, || {
            self.db.write(|db| {
                if let Some(cached) = key.resumable(db)? {
                    return Ok(Some(cached));
                }
                store::finish_deletes(db)?;
                if !store::deleted(db, owner, gid)? {
                    return Ok(None);
                }
                let response = Response::Ok(json!({"deleted":true}));
                key.finish(db, &response)?;
                Ok(Some(response))
            })
        })
        .await
    }

    /// None transfers sole ownership of the reply to the shim. Never race the
    /// shim's acknowledgement with a second response after passing the fd.
    pub async fn dispatch(
        self: &Arc<Self>,
        who: Identity,
        r: wire::Request,
        context: wire::ExecOptions,
        socket: &UnixStream,
    ) -> Result<Option<Response>> {
        crate::validate::request(&self.cfg, &who, &r, &context)?;
        let owner = &who.principal;
        let id = r.id.as_deref().unwrap_or_default();
        let key = &match &r.command {
            // A replay is subject to the original member credential too.
            Spawn { group, profile, .. } if profile.sharing == "shared" => Key::group(
                owner,
                group,
                id,
                &(&r.command, crate::config::credential_id(&r.token)?),
            )?
            .admission(),
            _ => Key::with_context(owner, &r.command, id, &context)?,
        };
        let db = &self.db;
        // A low watermark must not strand an active lease, consume additional
        // request IDs, or suppress a reply that is already durable.
        if !r.command.readonly()
            && !matches!(r.command, Stop { .. } | Delete { .. } | Remove { .. })
            && self.cfg.storage_pressure()?
        {
            if let Some(reply) = db.read(|db| key.cached(db))? {
                return Ok(Some(reply));
            }
            return Err(Error::new("StoragePressure", "host storage below watermark").into());
        }
        let result = match r.command {
            Info => {
                let global = who.allows(self.cfg.pool)
                    && self.cfg.pool_admitting()
                    && !db.read(store::pool_gate)?.blocked;
                let managed = self.cfg.catalog.primary.image.hvf_managed();
                Response::Ok(json!({
                    "version": wire::VERSION,
                    "capabilities": {"exec_context": 1, "file_tree": 1, "workspace": 1, "project_files": 1, "profiles": 1, "retained_sessions": 1, "park_receipts":1, "jobs": 1, "network":1, "workspace_archive":1, "shared":u8::from(!managed), "auto":1, "resource_policy":1, "reclaim_idle":1,"volumes":1},
                    "volume_limits": {"count":crate::volume::MAX_VOLUMES,"tree_bytes":agentbox::tree::MAX_TREE,"chunk_bytes":wire::MAX_ARTIFACT},
                    "resource_policy_allowed": who.allow_resource_policy && self.cfg.cgroup.is_some(),
                    "shared_members":if managed { 0 } else { shim::LANES },
                    "workspace_limits": {"tree_bytes":agentbox::tree::MAX_TREE, "chunk_bytes":wire::MAX_ARTIFACT},
                    "runtime_version": env!("CARGO_PKG_VERSION"),
                    "artifact_limits": {
                        "object_bytes": wire::MAX_ARTIFACT,
                        "group_bytes": artifacts::GROUP_BYTES,
                        "group_objects": artifacts::GROUP_OBJECTS,
                    },
                    "image": self.cfg.catalog.primary.image.digest,
                    "arch": self.cfg.catalog.primary.image.arch,
                    "accel": self.cfg.catalog.primary.image.accel,
                    "dev": self.cfg.catalog.primary.image.development(),
                    "hvf_managed": managed,
                    "enforced": self.cfg.cgroup.is_some(),
                    "profiles":self.cfg.catalog.describe(Some(&who)),
                    "slot_memory_mib": self.cfg.catalog.primary.slot_mib,
                    "landlock_scoped": self.cfg.catalog.primary.image.scoped,
                    "global": global,
                    "pool_strategy": if global { self.cfg.pool.strategy() } else { "off" },
                }))
            }
            Groups => Response::Ok(db.read(|db| store::groups(db, owner))?),
            Create {
                name,
                cpu,
                memory_mib,
            } => db.local(key, |db| store::create(db, owner, &name, cpu, memory_mib))?,
            Open { group } => Response::Ok(db.read(|db| store::group(db, owner, &group, false))?),
            Stats { group } => Response::Ok(self.stats(owner, &group)?),
            Agents { group } => Response::Ok(db.read(|db| {
                store::group(db, owner, &group, false)?;
                store::agents(db, &group)
            })?),
            Resize {
                group,
                version,
                cpu,
                memory_mib,
            } => db.local(key, |db| {
                store::resize(db, owner, &group, version, cpu, memory_mib)
            })?,
            Delete { group, force } => self.delete(owner, &group, force, key).await?,
            Prewarm {
                group,
                count,
                profile,
            } => self.prewarm(
                owner,
                &group,
                count,
                key,
                self.cfg.catalog.select(&profile)?,
            )?,
            Spawn {
                group,
                profile,
                names,
                warm,
                lease_s,
                timeout_s,
            } => {
                let anchor = [crate::shared::ANCHOR.to_owned()];
                let shared = (profile.sharing == "shared").then_some(names.as_slice());
                if shared.is_some() && names.len() > shim::LANES {
                    return Err(Error::capacity().into());
                }
                self.admit(Batch {
                    owner,
                    token: &r.token,
                    group: &group,
                    key,
                    names: if shared.is_some() { &anchor } else { &names },
                    machine: self.cfg.catalog.select(&profile)?,
                    retention: None,
                    shared,
                    pooled: profile.reuse != Reuse::None,
                    warm,
                    lease_s,
                    timeout_s,
                })
                .await?
            }
            Stop { group, agent } => match self
                .stop_member(owner, &group, &agent, &r.token, key)
                .await?
            {
                Some(reply) => reply,
                None => self.stop(owner, &group, &agent, key).await?,
            },
            Reclaimed {
                group,
                batch,
                timeout_s,
            } => Response::Ok(
                self.until(timeout_s, || {
                    db.read(|db| {
                        store::group(db, owner, &group, false)?;
                        store::report(db, &group, &batch)
                    })
                })
                .await?,
            ),
            Put {
                group,
                key: name,
                data,
            } => db.local(key, |db| {
                store::group(db, owner, &group, true)?;
                let bytes = STANDARD
                    .decode(data)
                    .map_err(|_| Error::invalid("invalid base64"))?;
                artifacts::put(db, &group, &name, &bytes, self.cfg.artifact_budget_bytes)
            })?,
            Get { group, key: name } => Response::Ok(db.read(|db| {
                store::group(db, owner, &group, true)?;
                Ok(json!({"data":STANDARD.encode(artifacts::get(db,&group,&name)?)}))
            })?),
            Artifacts { group } => Response::Ok(db.read(|db| {
                store::group(db, owner, &group, true)?;
                artifacts::list(db, &group)
            })?),
            Remove { group, key: name } => db.local(key, |db| {
                store::group(db, owner, &group, true)?;
                artifacts::remove(db, &group, &name)
            })?,
            Exec {
                group,
                agent,
                argv,
                timeout_s,
            } => {
                let execution = wire::id();
                let (s, member) = db.write(|db| {
                    store::group(db, owner, &group, true)?;
                    let (lease, member) = crate::shared::resolve(db, &group, &agent, &r.token)?;
                    let slot = store::current(db, &group, &lease)?;
                    if !context.is_empty() && self.cfg.catalog.for_slot(&slot).is_none() {
                        return Err(Error::new(
                            "Unsupported",
                            "start a new lease for this host version",
                        )
                        .into());
                    }
                    self.cfg.catalog.authorize(&slot, &who)?;
                    if slot.pooled && (!who.allows(self.cfg.pool) || !self.cfg.pool_enabled()) {
                        return Err(Error::denied().into());
                    }
                    if key.cached(db)?.is_some() {
                        return Err(Error::unknown().into());
                    }
                    // A stream cannot be replayed. Persist its consumed key before handoff.
                    key.begin(db)?;
                    let mut details = json!({"agent":lease,"execution":execution,"group":group});
                    if member.is_some() {
                        details["member"] = json!(agent);
                    }
                    store::audit(db, "exec", details)?;
                    Ok((slot, member))
                })?;
                let action = Control::Run {
                    member,
                    lease: if member.is_some() {
                        s.agent.clone().ok_or_else(Error::stale)?
                    } else {
                        agent
                    },
                    argv,
                    context,
                    timeout_s,
                    execution,
                };
                let _ = timeout(
                    Duration::from_secs(8),
                    shim::call(&self.cfg.slot_dir(&s), action, Some(socket)),
                )
                .await;
                return Ok(None);
            }
        };
        Ok(Some(result))
    }
}

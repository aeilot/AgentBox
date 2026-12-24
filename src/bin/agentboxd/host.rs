//! Host-side admission evidence and teardown. A lost RPC never frees capacity.
use super::{
    config::{self, Config},
    limits::Leaf,
    shim::{self, Boot, Control, Status},
    store::{self, Slot, Store},
    vm::Proof,
};
use anyhow::{Context, Result, bail, ensure};
use std::{fs, path::PathBuf, process::Stdio, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
    time::{Instant, sleep, timeout},
};

pub fn boot_id() -> Result<String> {
    #[cfg(target_os = "linux")]
    {
        let boot = fs::read_to_string("/proc/sys/kernel/random/boot_id")?;
        Ok(uuid::Uuid::parse_str(boot.trim())?.to_string())
    }
    #[cfg(target_os = "macos")]
    {
        // A wall clock or a PID is not evidence that the host rebooted.
        let mut bytes = [0u8; 64];
        let mut len = bytes.len();
        // SAFETY: the destination buffer and its capacity are valid for this
        // read-only, NUL-terminated sysctl query.
        let rc = unsafe {
            libc::sysctlbyname(
                c"kern.bootsessionuuid".as_ptr(),
                bytes.as_mut_ptr().cast(),
                &mut len,
                std::ptr::null_mut(),
                0,
            )
        };
        if rc != 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        let raw = bytes.get(..len).context("invalid host boot session")?;
        let boot = std::ffi::CStr::from_bytes_with_nul(raw)?.to_str()?;
        Ok(uuid::Uuid::parse_str(boot)?.to_string())
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    {
        Ok("dev".into())
    }
}

/// Only called with the writer lock and a confirmed different host boot.
/// Old PIDs and sockets can no longer identify workers on this kernel.
pub fn discard_previous_boot(
    slots: &std::path::Path,
    slot: &Slot,
    leaf: Option<Leaf>,
) -> Result<()> {
    ensure!(
        slot.id.len() == 32 && slot.id.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid reservation directory"
    );
    if let Some(leaf) = leaf {
        ensure!(
            !leaf.dir.try_exists()?,
            "unexpected reservation leaf after host restart"
        );
    }
    let dir = slots.join(&slot.id);
    let meta = match dir.symlink_metadata() {
        Ok(meta) => meta,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    ensure!(meta.is_dir(), "unexpected reservation path");
    ensure!(
        !super::vm::guarded_child_present(&dir)?,
        "unexpected live VMM after host restart"
    );
    let path = dir.join("alive.lock");
    let _guard = if path.try_exists()? {
        let file = fs::File::open(path)?;
        file.try_lock()
            .context("unexpected live shim after host restart")?;
        Some(file)
    } else {
        None
    };
    fs::remove_dir_all(dir)?;
    Ok(())
}

impl Config {
    pub fn slot_dir(&self, slot: &Slot) -> PathBuf {
        self.state.join("slots").join(&slot.id)
    }
    pub fn leaf(&self, slot: &Slot) -> Option<Leaf> {
        self.cgroup
            .as_deref()
            .map(|root| Leaf::new(root, &slot.id, slot.reserved_mib, slot.vcpus))
    }
    pub fn cpu(&self, slot: &Slot) -> Result<Option<u64>> {
        self.leaf(slot).map(|leaf| leaf.cpu()).transpose()
    }
    pub fn check_members(&self, slot: &Slot, status: &Status) -> Result<()> {
        if let Some(leaf) = self.leaf(slot) {
            leaf.verify()?;
            leaf.verify_policy(slot.resources)?;
            leaf.verify_pair(status.shim_pid, status.proof.vm_pid)?;
            ensure!(
                leaf.memory()? <= slot.reserved_mib * 1048576,
                "memory limit exceeded"
            );
        }
        Ok(())
    }

    pub async fn rpc(&self, slot: &Slot, action: Control) -> Result<Status> {
        let limit = if matches!(action, Control::Reset { .. }) {
            17
        } else {
            5
        };
        let response = timeout(
            Duration::from_secs(limit),
            shim::call(&self.slot_dir(slot), action, None),
        )
        .await??;
        ensure!(slot.id == response.slot, "wrong shim identity");
        Ok(response)
    }
    pub fn validate_status(
        &self,
        slot: &Slot,
        status: &Status,
        phase: &str,
        agent: Option<&str>,
    ) -> Result<()> {
        ensure!(
            self.catalog.for_slot(slot).is_some()
                && (!slot.pooled || self.pool_enabled())
                && slot.reusable == (slot.pooled && self.pool.max_resets > 0)
                && slot.reusable == status.proof.baseline_sha256.is_some(),
            "stale policy"
        );
        ensure!(
            status.phase == phase
                && status.lease.as_deref() == agent
                && status.slot == slot.id
                && Some(&status.proof) == slot.proof.as_ref()
                && status.proof.generation == slot.generation,
            "shim state mismatch"
        );
        self.check_members(slot, status)
    }

    pub async fn boot(&self, slot: &Slot) -> Result<Proof> {
        let machine = self
            .catalog
            .for_slot(slot)
            .context("unknown machine policy")?;
        let dir = self.slot_dir(slot);
        ensure!(!dir.try_exists()?, "duplicate reservation path");
        config::private(&dir)?;
        config::private(&dir.join("vmm"))?;
        fs::File::create_new(dir.join("alive.lock"))?;
        // A cache belongs to one daemon and its exact primary machine policy.
        // Only snapshot-authorized leases may consume a memory template.
        let cache = self
            .template
            .as_ref()
            .filter(|_| slot.reusable && slot.policy == self.catalog.primary.policy);
        let template_digest = cache
            .and_then(|cell| cell.get())
            .map(|template| template.stage(&dir))
            .transpose()?;
        let log = fs::File::create_new(dir.join("worker.log"))?;
        let leaf = self.leaf(slot);
        if let Some(cgroup) = &leaf {
            cgroup.create()?;
        }
        let stdout = if machine.image.hardened {
            crate::guard::start(leaf.as_ref().context("no watchdog leaf")?, &self.state)?
        } else if machine.image.uses_apple_guest() {
            // Only the shim writes to this pipe, after publishing the RPC socket.
            Stdio::piped()
        } else {
            Stdio::null()
        };
        let mut child = Command::new(std::env::current_exe()?)
            .arg("shim")
            .env_clear()
            .current_dir(&dir)
            .process_group(0)
            .stdin(Stdio::piped())
            .stdout(stdout)
            .stderr(log)
            .spawn()?;
        let pid = child.id().context("missing shim pid")?;
        let mut input = child.stdin.take().context("missing shim input")?;
        let published = child.stdout.take();
        tokio::spawn(async move {
            let _ = child.wait().await;
        });
        // The shim cannot fork a VMM until the full boot request and EOF arrive.
        if let Some(cgroup) = &leaf {
            cgroup.attach(pid)?;
        }
        let boot = Boot {
            trace_vm: machine.image.uses_apple_guest()
                && std::env::var_os(if machine.image.accel == "apple" {
                    "AGENTBOX_TRACE_VZ"
                } else {
                    "AGENTBOX_TRACE_HVF"
                })
                .is_some_and(|s| s == "1"),
            template_digest,
            image: machine.image.clone(),
            slot: slot.id.clone(),
            idle_s: self.idle_s,
            reusable: slot.reusable,
            pooled: slot.pooled,
        };
        input.write_all(&serde_json::to_vec(&boot)?).await?;
        drop(input);
        if let Some(mut published) = published {
            let signal = published
                .read_u8()
                .await
                .context("shim exited before publication")?;
            ensure!(signal == shim::PUBLISHED, "invalid publication signal");
        } else {
            let mut delay = 2;
            while !dir.join("shim.sock").try_exists()? {
                if !exists(pid)? {
                    bail!("shim exited during boot")
                }
                sleep(Duration::from_millis(delay)).await;
                delay = (delay * 2).min(12);
            }
        }
        let s = self.rpc(slot, Control::Status).await?;
        ensure!(
            s.shim_pid == pid
                && s.phase == "ready"
                && s.lease.is_none()
                && s.until_ms.is_none()
                && s.proof.generation == 0,
            "invalid boot report"
        );
        self.check_members(slot, &s)?;
        if let Some(cell) = cache {
            if let Some(expected) = &boot.template_digest {
                ensure!(
                    s.proof.baseline_sha256.as_ref() == Some(expected),
                    "template digest changed"
                );
                eprintln!("slot {} restored from primary template", slot.id);
            } else if cell.get().is_none() {
                let template = crate::vm::Template::capture(&dir, &s.proof)?;
                let _ = cell.set(template);
            }
        }
        Ok(s.proof)
    }

    pub async fn teardown(&self, slot: &Slot, db: &Store) -> Result<()> {
        let dir = self.slot_dir(slot);
        let leaf = self.leaf(slot);
        let start = Instant::now();
        let mut notify_after = start;
        let budget = Duration::from_secs(if leaf.is_some() { 5 } else { 20 });
        let mut killed = false;
        let mut guard = None;
        loop {
            // Refill and shutdown can overlap. A shim still starting QEMU owns
            // the lifetime lock before its socket is listening. Check again
            // while waiting for the lock, including on hosts without cgroups.
            if !killed && Instant::now() >= notify_after && dir.join("shim.sock").try_exists()? {
                let _ = timeout(Duration::from_secs(2), self.rpc(slot, Control::Destroy)).await;
                notify_after = Instant::now() + Duration::from_millis(250);
            }
            let populated = match &leaf {
                Some(l) if l.dir.try_exists()? => l.populated()?,
                _ => false,
            };
            let path = dir.join("alive.lock");
            if guard.is_none() && path.try_exists()? {
                let file = fs::File::open(&path)?;
                match file.try_lock() {
                    Ok(()) => guard = Some(file),
                    Err(std::fs::TryLockError::WouldBlock) => (),
                    Err(e) => return Err(e.into()),
                }
            }
            let locked = guard.is_none() && path.try_exists()?;
            if !locked && !populated {
                // No process is killed by a recycled numeric PID. Without cgroups,
                // an ambiguous PID stays charged, even if the shim has vanished.
                let pidfile = if dir.join("vmm").try_exists()? {
                    dir.join("vmm/vmm.pid")
                } else {
                    dir.join("vmm.pid")
                };
                let pid = if pidfile.try_exists()? {
                    Some(fs::read_to_string(pidfile)?.trim().parse::<u32>()?)
                } else {
                    slot.proof.as_ref().map(|p| p.vm_pid)
                };
                let live = pid.map(exists).transpose()?.unwrap_or(false);
                if !(live || cfg!(target_os = "macos") && super::vm::guarded_child_present(&dir)?) {
                    break;
                }
                if leaf.is_none() && start.elapsed() > Duration::from_millis(300) && !killed {
                    // A parked HVF child may still be bringing up the QMP socket.
                    killed = matches!(
                        timeout(Duration::from_secs(1), super::vm::quit_orphan(&dir)).await,
                        Ok(Ok(()))
                    );
                }
            }
            if let Some(l) = &leaf
                && populated
                && !killed
                && start.elapsed() > Duration::from_secs(1)
            {
                l.kill()?;
                killed = true;
            }
            ensure!(start.elapsed() < budget, "unconfirmed VMM exit");
            let delay = if start.elapsed() < Duration::from_millis(40) {
                2
            } else {
                25
            };
            sleep(Duration::from_millis(delay)).await;
        }
        if let Some(l) = leaf
            && l.dir.try_exists()?
        {
            let cpu = l.cpu()?;
            db.write(|db| store::checkpoint_cpu(db, &slot.id, cpu))?;
            fs::remove_dir(&l.dir)?;
        }
        if dir.try_exists()? {
            fs::remove_dir_all(&dir)?;
        }
        Ok(())
    }
}

fn exists(pid: u32) -> Result<bool> {
    ensure!(pid > 1 && pid <= i32::MAX as u32, "invalid pid");
    // PID 1 in a minimal guest may delay reaping orphans. A zombie has
    // already released its descriptors and is no longer runnable.
    #[cfg(target_os = "linux")]
    if let Ok(stat) = fs::read_to_string(format!("/proc/{pid}/stat"))
        && stat
            .rsplit_once(") ")
            .is_some_and(|(_, tail)| tail.starts_with("Z "))
    {
        return Ok(false);
    }
    match nix::sys::signal::kill(nix::unistd::Pid::from_raw(pid as i32), None) {
        Ok(()) | Err(nix::errno::Errno::EPERM) => Ok(true),
        Err(nix::errno::Errno::ESRCH) => Ok(false),
        Err(e) => Err(e.into()),
    }
}

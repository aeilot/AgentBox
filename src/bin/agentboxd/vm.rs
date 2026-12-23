//! The only VMM adapter. No caller-controlled QEMU arguments, disks or host mounts.
use agentbox::protocol::{Decoder, id, send};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read},
    os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};

const BASELINE: &str = "baseline.qcow2";
const WORKING: &str = "vmm/state.qcow2";
const GUEST_PROTOCOL: u32 = 7;

/// Bounded vocabulary for logging a failed handover without any frame contents.
#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    ConnectGuest,
    ConnectQmp,
    Greeting,
    Capabilities,
    Accelerator,
    Ready,
    PrepareWrite,
    Prepared,
    Save,
    Quiesce,
    DrainPause,
    Disarm,
    BeforeRestore,
    Copy,
    Digest,
    Attach,
    Load,
    Detach,
    Unlink,
    AfterRestore,
    Resume,
    ProbeWrite,
    Probe,
    VerifyWrite,
    Verify,
    Pause,
    AfterVerify,
    Generation,
    Timeout,
}

impl std::fmt::Display for Stage {
    fn fmt(&self, out: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(out, "{self:?}")
    }
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Stall {
    stage: Stage,
    elapsed_ms: u64,
}

/// Owned by the caller, so a cancelled future cannot erase its last step.
#[derive(Default)]
pub struct Progress(Option<(Stage, std::time::Instant)>);

impl Progress {
    pub async fn during<T>(
        &mut self,
        stage: Stage,
        operation: impl Future<Output = Result<T>>,
    ) -> Result<T> {
        self.0 = Some((stage, std::time::Instant::now()));
        let result = operation.await.context(stage);
        self.0 = None;
        result
    }
    pub fn stalled(&self) -> Option<Stall> {
        self.0.map(|(stage, start)| Stall {
            stage,
            elapsed_ms: start.elapsed().as_millis() as u64,
        })
    }
}

/// QMP can update qcow2 metadata on load. Never re-seal bytes from a restore.
/// The baseline is outside the VMM's writable subtree. Each attachment uses a
/// private, newly created file with the exact same digest as the first save.
fn copy_state(from: &Path, to: &Path) -> Result<String> {
    let mut input = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(from)?;
    let meta = input.metadata()?;
    ensure!(
        meta.is_file() && meta.nlink() == 1 && (1..=1024 * 1024 * 1024).contains(&meta.len()),
        "invalid snapshot source"
    );
    let mut output = File::create_new(to)?;
    let length = io::copy(&mut input, &mut output)?;
    ensure!(length == meta.len(), "incomplete snapshot copy");
    drop(output);
    checksum(to)
}
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    net::UnixStream,
    process::{Child, Command},
    time::{sleep, timeout},
};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Image {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub network: Option<crate::network::Network>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tools: Option<String>,
    pub vcpus: u32,
    pub guest_memory_mib: u32,
    pub arch: String,
    pub dir: PathBuf,
    pub digest: String,
    pub qemu: PathBuf,
    pub qemu_img: PathBuf,
    pub qemu_sha256: String,
    pub qemu_img_sha256: Option<String>,
    pub accel: String,
    pub hardened: bool,
    pub scoped: bool,
}
pub fn checksum(file: &Path) -> Result<String> {
    let mut hash = Sha256::new();
    std::io::copy(&mut std::fs::File::open(file)?, &mut hash)?;
    Ok(hex::encode(hash.finalize()))
}
pub fn check_arch(dir: &Path, arch: &str) -> Result<()> {
    let mut header = [0u8; 0x206];
    File::open(dir.join("kernel"))?.read_exact(&mut header)?;
    ensure!(
        match arch {
            "aarch64" => &header[56..60] == b"ARM\x64",
            "x86_64" => &header[0x202..] == b"HdrS",
            _ => false,
        },
        "kernel does not match the configured architecture"
    );
    Ok(())
}

pub fn image_id(dir: &Path) -> Result<String> {
    let kernel = checksum(&dir.join("kernel"))?;
    let initrd = checksum(&dir.join("initrd.gz"))?;
    Ok(format!(
        "sha256:{:x}",
        Sha256::digest(format!("{kernel}:{initrd}"))
    ))
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct Proof {
    pub vm_pid: u32,
    pub boot_id: String,
    pub generation: u64,
    pub verification: String,
    pub guest_identity: String,
    pub baseline_sha256: Option<String>,
}

pub struct Vm {
    child: Child,
    qmp: BufReader<UnixStream>,
    pub guest: BufReader<UnixStream>,
    pub decoder: Decoder,
    pub proof: Proof,
    last_sample: String,
}

async fn connect(sock: &str, child: &mut Child) -> Result<UnixStream> {
    loop {
        if let Some(status) = child.try_wait()? {
            bail!("QEMU exited during boot ({status})")
        }
        match UnixStream::connect(sock).await {
            Ok(s) => return Ok(s),
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
                ) =>
            {
                sleep(Duration::from_millis(15)).await;
            }
            Err(e) => return Err(e.into()),
        }
    }
}

fn launch(image: &Image, reusable: bool) -> Result<Child> {
    let arm = image.arch == "aarch64";
    let mut machine = String::from(if arm { "virt,gic-version=3" } else { "microvm" });
    if cfg!(target_os = "linux") {
        machine.push_str(",mem-merge=off,dump-guest-core=off");
    }
    let mut cmd = Command::new(&image.qemu);
    cmd.current_dir("vmm")
        .env_clear()
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::inherit())
        .kill_on_drop(true)
        .args([
            "-nodefaults",
            "-pidfile",
            "vmm.pid",
            "-no-user-config",
            "-display",
            "none",
            "-monitor",
            "none",
            "-no-reboot",
            "-nic",
            "none",
            "-serial",
            "null",
            "-m",
            &format!("{}M", image.guest_memory_mib),
            "-smp",
            &image.vcpus.to_string(),
            "-machine",
            &machine,
            "-accel",
            &image.accel,
            "-cpu",
            if image.accel == "tcg" { "max" } else { "host" },
            "-append",
            if image.network.is_some() {
                "panic=-1 quiet agentbox_network=1"
            } else {
                "panic=-1 quiet"
            },
            "-qmp",
            "unix:qmp.sock,server=on,wait=off",
            "-chardev",
            "socket,id=rpc,path=guest.sock,server=on,wait=on",
            "-device",
            if arm {
                "virtio-serial-pci"
            } else {
                "virtio-serial-device"
            },
            "-device",
            "virtserialport,nr=1,chardev=rpc,name=org.agentbox.rpc",
        ])
        .arg("-kernel")
        .arg(image.dir.join("kernel"))
        .arg("-initrd")
        .arg(image.dir.join("initrd.gz"));
    if image.network.is_some() {
        ensure!(!reusable, "network must be private");
        cmd.args([
            "-chardev",
            "socket,id=network,path=network.sock,server=on,wait=off",
            "-device",
            "virtserialport,nr=2,chardev=network,name=org.agentbox.network",
        ]);
    }
    if reusable {
        // An unconnected block node stores the trusted baseline. No guest-accessible disk.
        cmd.args([
            "-blockdev",
            "driver=qcow2,node-name=state,file.driver=file,file.filename=state.qcow2",
        ]);
    }
    if image.hardened {
        cmd.args([
            "-sandbox",
            "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
        ]);
    }
    #[cfg(target_os = "linux")]
    {
        use std::os::fd::AsRawFd;
        let parent = std::process::id();
        let filter = image.hardened.then(super::linux::vmm_filter).transpose()?;
        let rules = image
            .hardened
            .then(|| super::linux::vmm_rules(image))
            .transpose()?;
        // SAFETY: only async-signal-safe syscalls between fork and exec. The parent
        // check closes the race between fork and installing the death signal.
        unsafe {
            cmd.pre_exec(move || {
                if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL, 0, 0, 0) != 0 {
                    return Err(io::Error::last_os_error());
                }
                if libc::getppid() as u32 != parent {
                    return Err(io::Error::from_raw_os_error(libc::ESRCH));
                }
                if let Some(rules) = &rules
                    && libc::syscall(libc::SYS_landlock_restrict_self, rules.as_raw_fd(), 0u32) != 0
                {
                    return Err(io::Error::last_os_error());
                }
                if let Some(program) = &filter {
                    // The kernel copies this classic BPF array before returning.
                    let filter = libc::sock_fprog {
                        len: program.len() as u16,
                        filter: program.as_ptr().cast_mut().cast(),
                    };
                    if libc::syscall(libc::SYS_seccomp, libc::SECCOMP_SET_MODE_FILTER, 0, &filter)
                        != 0
                    {
                        return Err(io::Error::last_os_error());
                    }
                }
                Ok(())
            });
        }
    }
    Ok(cmd.spawn()?)
}

impl Vm {
    pub async fn boot(image: &Image, reusable: bool, progress: &mut Progress) -> Result<Self> {
        ensure!(
            image_id(&image.dir)? == image.digest,
            "image changed on disk"
        );
        ensure!(
            checksum(&image.qemu)? == image.qemu_sha256,
            "VMM changed on disk"
        );
        if reusable {
            ensure!(
                Some(checksum(&image.qemu_img)?) == image.qemu_img_sha256,
                "snapshot utility changed on disk"
            );
            let status = Command::new(&image.qemu_img)
                .env_clear()
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .kill_on_drop(true)
                .args(["create", "-q", "-f", "qcow2", WORKING, "16M"])
                .status()
                .await?;
            ensure!(status.success(), "qemu-img failed: {status}");
        }
        let mut child = launch(image, reusable)?;
        let vm_pid = child.id().context("missing VMM pid")?;
        let guest = BufReader::new(
            progress
                .during(Stage::ConnectGuest, connect("vmm/guest.sock", &mut child))
                .await?,
        );
        let qmp = BufReader::new(
            progress
                .during(Stage::ConnectQmp, connect("vmm/qmp.sock", &mut child))
                .await?,
        );
        let mut vm = Self {
            child,
            qmp,
            guest,
            decoder: Decoder::default(),
            last_sample: String::new(),
            proof: Proof {
                vm_pid,
                boot_id: id(),
                generation: 0,
                verification: String::new(),
                guest_identity: String::new(),
                baseline_sha256: None,
            },
        };
        let greeting: Value = progress
            .during(Stage::Greeting, async {
                Ok(Decoder::default().receive(&mut vm.qmp).await?)
            })
            .await?;
        ensure!(greeting["QMP"].is_object(), "missing QMP greeting");
        progress
            .during(Stage::Capabilities, vm.qmp("qmp_capabilities", json!({})))
            .await?;
        if image.accel == "kvm" {
            ensure!(
                progress
                    .during(Stage::Accelerator, vm.qmp("query-kvm", json!({})))
                    .await?["enabled"]
                    == true,
                "KVM unavailable"
            );
        }
        let ready: Value = progress
            .during(Stage::Ready, async {
                // Leave room in a normal admission window to retire a stalled
                // accelerator boot and start a different, never-bound VM.
                let receive = vm.decoder.receive(&mut vm.guest);
                if image.accel == "tcg" {
                    Ok(receive.await?)
                } else {
                    Ok(timeout(Duration::from_secs(22), receive)
                        .await
                        .context("guest init timeout")??)
                }
            })
            .await?;
        ensure!(
            ready == json!({"event":"ready","version":GUEST_PROTOCOL}),
            "invalid guest handshake"
        );
        progress
            .during(Stage::PrepareWrite, async {
                Ok(send(
                    vm.guest.get_mut(),
                    &json!({"op":"prepare","version":GUEST_PROTOCOL}),
                )
                .await?)
            })
            .await?;
        let prepared: Value = progress
            .during(Stage::Prepared, async {
                Ok(vm.decoder.receive(&mut vm.guest).await?)
            })
            .await?;
        let mut expected = json!({"event":"prepared","version":GUEST_PROTOCOL});
        if let Some(role) = &image.tools {
            ensure!(!reusable, "tool images need a private lease");
            expected["tools"] = json!(role);
        }
        ensure!(prepared == expected, "guest preparation failed");
        vm.quiet_channel()?;
        if reusable {
            // Allow initial virtio traffic to settle before freezing. A quiet
            // interval is not proof of a working channel. Every incarnation
            // must complete its own probe and verification after resume.
            ensure!(
                timeout(Duration::from_millis(50), vm.guest.fill_buf())
                    .await
                    .is_err(),
                "guest channel not quiet before snapshot"
            );
            progress.during(Stage::Pause, vm.pause()).await?;
            vm.quiet_channel()?;
            progress.during(Stage::Save, vm.snapshot("save")).await?;
            progress.during(Stage::Detach, vm.detach_state()).await?;
            vm.proof.baseline_sha256 = Some(copy_state(Path::new(WORKING), Path::new(BASELINE))?);
            fs::set_permissions(BASELINE, fs::Permissions::from_mode(0o400))?;
            fs::remove_file(WORKING)?;
            vm.quiet_channel()?;
            progress.during(Stage::Resume, vm.resume()).await?;
        }
        vm.initialize(progress).await?;
        progress.during(Stage::Pause, vm.pause()).await?;
        vm.quiet_channel()?;
        Ok(vm)
    }

    async fn qmp(&mut self, name: &str, args: Value) -> Result<Value> {
        let req = id();
        send(
            self.qmp.get_mut(),
            &json!({"execute":name,"arguments":args,"id":req}),
        )
        .await?;
        loop {
            let msg: Value = Decoder::default().receive(&mut self.qmp).await?;
            if msg.get("event").is_some() {
                continue;
            }
            ensure!(msg["id"] == req, "unexpected QMP reply");
            if let Some(error) = msg.get("error") {
                bail!("{name} failed: {error}")
            }
            return msg.get("return").cloned().context("missing QMP return");
        }
    }

    pub async fn pause(&mut self) -> Result<()> {
        self.qmp("stop", json!({})).await?;
        let status = self.qmp("query-status", json!({})).await?;
        ensure!(
            status["status"] == "paused" && status["running"] == false,
            "VM not paused"
        );
        Ok(())
    }
    pub async fn resume(&mut self) -> Result<()> {
        self.qmp("cont", json!({})).await?;
        ensure!(
            self.qmp("query-status", json!({})).await?["running"] == true,
            "VM not running"
        );
        Ok(())
    }

    async fn snapshot(&mut self, action: &str) -> Result<()> {
        let job = format!("abx-{action}");
        self.qmp(
            &format!("snapshot-{action}"),
            json!({
                "job-id":job,"tag":"clean","vmstate":"state","devices":["state"]
            }),
        )
        .await?;
        loop {
            let jobs = self.qmp("query-jobs", json!({})).await?;
            let found = jobs
                .as_array()
                .and_then(|list| list.iter().find(|v| v["id"] == job))
                .context("missing snapshot job")?;
            if found["status"] == "concluded" {
                ensure!(
                    found.get("error").is_none(),
                    "snapshot failed: {}",
                    found["error"]
                );
                self.qmp("job-dismiss", json!({"id":job})).await?;
                return Ok(());
            }
            sleep(Duration::from_millis(15)).await;
        }
    }

    // No state node is left open while the lease is active. This also
    // flushes the qcow2 metadata before taking the integrity measurement.
    async fn detach_state(&mut self) -> Result<()> {
        self.qmp("blockdev-del", json!({"node-name":"state"}))
            .await?;
        let nodes = self
            .qmp("query-named-block-nodes", json!({"flat":true}))
            .await?;
        ensure!(
            nodes.as_array().is_some_and(|nodes| nodes.is_empty()),
            "unexpected live block device"
        );
        Ok(())
    }

    pub async fn quiesce(&mut self) -> Result<()> {
        // An exit frame closes the guest -> host side of one command. A
        // final EOF or cancellation may still be on the opposite path.
        // Hold the watchdog until PID 1 acknowledges this in-order barrier.
        let nonce = id();
        send(
            self.guest.get_mut(),
            &json!({"op":"quiesce","epoch":self.proof.verification,"nonce":nonce}),
        )
        .await?;
        let reply: Value = self.decoder.receive(&mut self.guest).await?;
        ensure!(
            reply == json!({"event":"quiesced","epoch":self.proof.verification,"nonce":nonce}),
            "guest did not confirm quiescence"
        );
        self.quiet_channel()
    }

    fn quiet_channel(&self) -> Result<()> {
        ensure!(
            self.decoder.is_empty() && self.guest.buffer().is_empty(),
            "unconsumed guest frame"
        );
        // Check the kernel queue directly. The Tokio readiness cache can
        // report WouldBlock without issuing a syscall.
        use nix::sys::socket::{MsgFlags, recv};
        use std::os::fd::AsRawFd;
        let mut byte = [0; 1];
        ensure!(
            matches!(
                recv(
                    self.guest.get_ref().as_raw_fd(),
                    &mut byte,
                    MsgFlags::MSG_PEEK | MsgFlags::MSG_DONTWAIT
                ),
                Err(nix::errno::Errno::EAGAIN)
            ),
            "residual data or closed channel"
        );
        Ok(())
    }

    async fn initialize(&mut self, progress: &mut Progress) -> Result<()> {
        let nonce = id();
        progress
            .during(Stage::ProbeWrite, async {
                send(self.guest.get_mut(), &json!({"op":"probe","nonce":nonce})).await?;
                Ok(())
            })
            .await?;
        progress
            .during(Stage::Probe, async {
                let reply: Value = self.decoder.receive(&mut self.guest).await?;
                ensure!(
                    reply == json!({"event":"online","nonce":nonce}),
                    "invalid guest probe"
                );
                self.quiet_channel()
            })
            .await?;
        self.verify(progress, &nonce).await.context(Stage::Verify)
    }

    async fn verify(&mut self, progress: &mut Progress, nonce: &str) -> Result<()> {
        let challenge = id();
        let mut seed = [0u8; 64];
        std::fs::File::open("/dev/urandom")?.read_exact(&mut seed)?;
        progress
            .during(Stage::VerifyWrite, async {
                send(
                    self.guest.get_mut(),
                    &json!({"op":"verify","challenge":challenge,"nonce":nonce,"seed":STANDARD.encode(seed)}),
                )
                .await?;
                Ok(())
            })
            .await?;
        let result: Value = progress
            .during(Stage::Verify, async {
                Ok(self.decoder.receive(&mut self.guest).await?)
            })
            .await?;
        ensure!(
            result["event"] == "verified"
                && result["challenge"] == challenge
                && result["nonce"] == nonce
                && result["fresh"] == true
                && result["clean"] == true,
            "guest baseline check failed"
        );
        let sample = result["sample"].as_str().context("missing random sample")?;
        ensure!(
            sample != self.last_sample && STANDARD.decode(sample)?.len() == 32,
            "random state not refreshed"
        );
        self.last_sample = sample.into();
        let identity = result["identity"]
            .as_str()
            .context("missing guest identity")?;
        ensure!(
            identity.len() == 32
                && identity.bytes().all(|c| c.is_ascii_hexdigit())
                && identity != self.proof.guest_identity,
            "guest identity not renewed"
        );
        self.proof.guest_identity = identity.into();
        self.proof.verification = challenge;
        Ok(())
    }

    pub async fn reset(&mut self, progress: &mut Progress) -> Result<()> {
        self.quiet_channel().context(Stage::BeforeRestore)?;
        let digest = copy_state(Path::new(BASELINE), Path::new(WORKING)).context(Stage::Copy)?;
        if self.proof.baseline_sha256.as_ref() != Some(&digest) {
            return Err(anyhow::anyhow!(
                "restore copy does not match original baseline"
            ))
            .context(Stage::Digest);
        }
        progress
            .during(
                Stage::Attach,
                self.qmp(
                    "blockdev-add",
                    json!({"node-name":"state","driver":"qcow2",
            "file":{"driver":"file","filename":"state.qcow2"}}),
                ),
            )
            .await?;
        progress.during(Stage::Load, self.snapshot("load")).await?;
        progress.during(Stage::Detach, self.detach_state()).await?;
        fs::remove_file(WORKING).context(Stage::Unlink)?;
        self.quiet_channel().context(Stage::AfterRestore)?;
        progress.during(Stage::Resume, self.resume()).await?;
        self.initialize(progress).await?;
        progress.during(Stage::Pause, self.pause()).await?;
        self.quiet_channel().context(Stage::AfterVerify)?;
        self.proof.generation = self
            .proof
            .generation
            .checked_add(1)
            .context(Stage::Generation)?;
        Ok(())
    }

    pub fn alive(&mut self) -> Result<bool> {
        Ok(self.child.try_wait()?.is_none())
    }

    pub async fn destroy(&mut self) -> Result<()> {
        if self.alive()? {
            let _ = timeout(Duration::from_secs(1), self.qmp("quit", json!({}))).await;
            if timeout(Duration::from_secs(2), self.child.wait())
                .await
                .is_err()
            {
                self.child.kill().await?;
            }
        }
        self.child.wait().await?;
        Ok(())
    }
}

/// Only for a private development VM after the shim lifetime lock is acquired.
pub async fn quit_orphan(dir: &Path) -> Result<()> {
    let path = if dir.join("vmm").try_exists()? {
        dir.join("vmm/qmp.sock")
    } else {
        dir.join("qmp.sock")
    };
    let mut io = BufReader::new(UnixStream::connect(path).await?);
    let mut decoder = Decoder::default();
    let greeting: Value = decoder.receive(&mut io).await?;
    ensure!(greeting["QMP"].is_object(), "invalid QMP");
    send(io.get_mut(), &json!({"execute":"qmp_capabilities"})).await?;
    let response: Value = decoder.receive(&mut io).await?;
    ensure!(response.get("return").is_some(), "QMP not ready");
    send(io.get_mut(), &json!({"execute":"quit"})).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn stale_online_reply_cannot_unlock_verification() -> Result<()> {
        // Only the data channel is used. Do not boot a VMM or leave a child running.
        let mut child = Command::new("true").spawn()?;
        child.wait().await?;
        let (guest, peer) = UnixStream::pair()?;
        let (qmp, _monitor) = UnixStream::pair()?;
        let mut vm = Vm {
            child,
            qmp: BufReader::new(qmp),
            guest: BufReader::new(guest),
            decoder: Decoder::default(),
            proof: Proof {
                vm_pid: 100,
                generation: 4,
                boot_id: id(),
                guest_identity: id(),
                verification: id(),
                baseline_sha256: Some("f".repeat(64)),
            },
            last_sample: String::new(),
        };
        let original = vm.proof.clone();
        let mut peer = BufReader::new(peer);
        let mut progress = Progress::default();
        let stale = async {
            let probe: Value = Decoder::default().receive(&mut peer).await?;
            assert_eq!(probe["op"], "probe");
            assert!(probe.get("seed").is_none());
            assert!(probe.get("challenge").is_none());
            send(peer.get_mut(), &json!({"event":"online","nonce":"stale"})).await?;
            Ok::<_, anyhow::Error>(())
        };
        let (response, received) = timeout(Duration::from_secs(2), async {
            tokio::join!(vm.initialize(&mut progress), stale)
        })
        .await?;
        received?;
        assert!(matches!(
            response.unwrap_err().downcast_ref::<Stage>(),
            Some(Stage::Probe)
        ));
        assert_eq!(vm.proof, original);
        assert!(peer.buffer().is_empty());
        // No second probe or seed was queued after the wrong reply.
        assert!(
            timeout(Duration::from_millis(5), peer.fill_buf())
                .await
                .is_err()
        );
        Ok(())
    }
}

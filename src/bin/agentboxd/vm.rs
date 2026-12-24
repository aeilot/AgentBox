//! Host-selected VMM adapters. No caller-controlled VMM arguments or host mounts.
mod guarded;
mod seal;
mod vz;
use agentbox::protocol::{Decoder, id, send};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
pub use guarded::{Backend as GuardedBackend, guarded_child_present};
use seal::Seal;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};

const BASELINE: &str = "baseline.qcow2";
const APPLE_STATE: &str = "vmm/machine.vzstate";
const APPLE_LAYER: &str = "runtime.sqfs";
const WORKING: &str = "vmm/state.qcow2";
const GUEST_PROTOCOL: u32 = 7;

/// Bounded vocabulary for logging a failed handover without any frame contents.
#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    BootVerify,
    Launch,
    ImageVerify,
    Seal,
    StopAck,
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
    Reconnect,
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
pub struct Progress {
    current: Option<(Stage, std::time::Instant)>,
    trace_vm: bool,
}

impl Progress {
    pub fn new(trace_vm: bool) -> Self {
        Self {
            current: None,
            trace_vm,
        }
    }

    pub async fn during<T>(
        &mut self,
        stage: Stage,
        operation: impl Future<Output = Result<T>>,
    ) -> Result<T> {
        let start = std::time::Instant::now();
        self.current = Some((stage, start));
        let result = operation.await.context(stage);
        if self.trace_vm && result.is_ok() {
            // A fixed vocabulary and elapsed time only. Never log guest frames.
            // The worker shares this descriptor. Format before writing so
            // another process can't insert a record between format arguments.
            let record = format!("vm_us {stage} {}\n", start.elapsed().as_micros());
            let _ = io::stderr().write_all(record.as_bytes());
        }
        self.current = None;
        result
    }
    pub fn stalled(&self) -> Option<Stall> {
        self.current.map(|(stage, start)| Stall {
            stage,
            elapsed_ms: start.elapsed().as_millis() as u64,
        })
    }
}

/// QMP can update qcow2 metadata on load. Never re-seal bytes from a restore.
/// The baseline is outside the VMM's writable subtree. Each attachment uses a
/// private, newly created file with the exact same digest as the first save.
fn stage_copy(from: &Path, to: &Path) -> Result<()> {
    let mut input = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(from)?;
    let meta = input.metadata()?;
    ensure!(
        meta.is_file() && meta.nlink() == 1 && (1..=1024 * 1024 * 1024).contains(&meta.len()),
        "invalid snapshot source"
    );
    #[cfg(target_os = "macos")]
    if from == Path::new(APPLE_STATE)
        || to == Path::new(APPLE_STATE)
        || to == Path::new(APPLE_LAYER)
        || to == Path::new(vz::BOOT_COPY)
        || from == Path::new(WORKING)
        || to == Path::new(WORKING)
    {
        use std::{ffi::CString, os::fd::AsRawFd};
        let path = CString::new(to.as_os_str().as_encoded_bytes())?;
        // SAFETY: input and the NUL-terminated destination live through the
        // call. APFS creates a new inode; it never overwrites a prior file.
        if unsafe { libc::fclonefileat(input.as_raw_fd(), libc::AT_FDCWD, path.as_ptr(), 0) } == 0 {
            if to == Path::new(WORKING) || to == Path::new(vz::BOOT_COPY) {
                // The source may be read-only. Only the disposable copy is writable.
                fs::set_permissions(to, fs::Permissions::from_mode(0o600))?;
            }
            return Ok(());
        }
        let error = io::Error::last_os_error();
        if !matches!(error.raw_os_error(), Some(libc::ENOTSUP | libc::EXDEV)) {
            return Err(error.into());
        }
    }
    let mut output = File::create_new(to)?;
    let length = io::copy(&mut input, &mut output)?;
    ensure!(length == meta.len(), "incomplete snapshot copy");
    Ok(())
}

fn copy_state(from: &Path, to: &Path) -> Result<String> {
    stage_copy(from, to)?;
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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub apple_files: Option<BootFiles>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub guarded: Option<GuardedBackend>,
    pub qemu_img_sha256: Option<String>,
    pub accel: String,
    pub hardened: bool,
    pub scoped: bool,
}
pub fn checksum(file: &Path) -> Result<String> {
    let mut hash = Sha256::new();
    let mut input = File::open(file)?;
    let mut buffer = vec![0; 128 * 1024];
    loop {
        let n = input.read(&mut buffer)?;
        if n == 0 {
            break;
        }
        hash.update(&buffer[..n]);
    }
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
    Ok(image_digest(&kernel, &initrd))
}

fn image_digest(kernel: &str, initrd: &str) -> String {
    format!(
        "sha256:{}",
        hex::encode(Sha256::digest(format!("{kernel}:{initrd}")))
    )
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BootFiles {
    kernel: Seal,
    ramdisk: Seal,
    worker: Seal,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    layer: Option<Seal>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    boot_seed: bool,
}

impl BootFiles {
    pub fn pin(
        dir: &Path,
        worker: &Path,
        runtime_layer: bool,
        boot_seed: bool,
    ) -> Result<(String, String, Self)> {
        ensure!(
            !boot_seed || runtime_layer,
            "VZ boot seed requires a runtime layer"
        );
        let layer = if runtime_layer {
            let path = dir.join(APPLE_LAYER);
            let metadata = path.symlink_metadata()?;
            ensure!(
                metadata.is_file()
                    && (4096..=64 << 20).contains(&metadata.len())
                    && metadata.len() % 4096 == 0,
                "invalid SquashFS layer size"
            );
            Some(Seal::pin(&path)?)
        } else {
            None
        };
        let ramdisk = dir.join(if boot_seed { vz::RAMDISK } else { "initrd.gz" });
        let files = Self {
            kernel: Seal::pin(&dir.join("kernel"))?,
            ramdisk: Seal::pin_checked(&ramdisk, |prefix| vz::check_format(prefix, boot_seed))?,
            worker: Seal::pin(worker)?,
            layer,
            boot_seed,
        };
        let (image, worker) = files.identities();
        Ok((image, worker, files))
    }

    fn identities(&self) -> (String, String) {
        let base = image_digest(&self.kernel.digest, &self.ramdisk.digest);
        let identity = match &self.layer {
            Some(layer) => image_digest(&format!("apple-squashfs-v1:{base}"), &layer.digest),
            None => base,
        };
        (identity, self.worker.digest.clone())
    }
}

impl Image {
    pub fn apple_boot_seed(&self) -> bool {
        self.apple_files.as_ref().is_some_and(|f| f.boot_seed)
    }

    pub fn hvf_managed(&self) -> bool {
        self.accel == "hvf-guarded" && self.guarded.as_ref().is_some_and(|b| b.managed)
    }

    pub fn development(&self) -> bool {
        !self.hardened && !self.hvf_managed()
    }

    pub fn uses_apple_guest(&self) -> bool {
        matches!(self.accel.as_str(), "apple" | "hvf-guarded")
    }

    pub fn hvf_policy_hash(&self) -> Option<&str> {
        self.guarded
            .as_ref()
            .map(|b| b.report.policy_sha256.as_str())
    }

    async fn create_state(&self) -> Result<()> {
        ensure!(
            Some(checksum(&self.qemu_img)?) == self.qemu_img_sha256,
            "snapshot utility changed on disk"
        );
        let status = Command::new(&self.qemu_img)
            .env_clear()
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .kill_on_drop(true)
            .args(["create", "-q", "-f", "qcow2", WORKING, "16M"])
            .status()
            .await?;
        ensure!(status.success(), "qemu-img failed: {status}");
        Ok(())
    }

    fn verify_before_launch(&self) -> Result<Option<RuntimeLayer>> {
        let mut layer = None;
        let (guest, worker) = if self.uses_apple_guest() {
            let files = self.apple_files.as_ref().context("missing boot seals")?;
            if self.accel == "hvf-guarded" {
                // GuardedHVF re-reads and authenticates all host code and
                // guest inputs in a single bounded pass before exec. Keep the
                // layer descriptor here for independent lease-time checks.
                ensure!(self.guarded.is_some(), "missing GuardedHVF admission");
                layer = self.stage_layer(files)?;
            } else {
                seal::verify(&[(&self.qemu, &files.worker)])?;
            }
            files.identities()
        } else {
            (image_id(&self.dir)?, checksum(&self.qemu)?)
        };
        ensure!(guest == self.digest, "image changed on disk");
        ensure!(worker == self.qemu_sha256, "VMM changed on disk");
        Ok(layer)
    }

    fn stage_layer(&self, files: &BootFiles) -> Result<Option<RuntimeLayer>> {
        let Some(seal) = &files.layer else {
            return Ok(None);
        };
        let layer = Path::new(APPLE_LAYER);
        stage_copy(&self.dir.join(APPLE_LAYER), layer)?;
        fs::set_permissions(layer, fs::Permissions::from_mode(0o400))?;
        let runtime = RuntimeLayer::open(layer, seal.clone())?;
        runtime.check_binding(layer)?;
        Ok(Some(runtime))
    }

    fn verify_guest(
        &self,
        files: &BootFiles,
        private: Option<&File>,
    ) -> Result<Option<RuntimeLayer>> {
        ensure!(
            private.is_some() == files.boot_seed,
            "incorrect VZ boot mode"
        );
        let kernel = self.dir.join("kernel");
        let ramdisk = self.dir.join("initrd.gz");
        let mut checks = vec![(kernel.as_path(), &files.kernel)];
        if private.is_none() {
            checks.push((ramdisk.as_path(), &files.ramdisk));
        }
        let runtime = self.stage_layer(files)?;
        if files.boot_seed
            && let Some(layer) = &runtime
        {
            vz::advise_read(&layer.backing)?;
        }
        if let Some(seal) = &files.layer {
            checks.push((Path::new(APPLE_LAYER), seal));
        }
        seal::verify_with_ramdisk(&checks, private.map(|file| (file, &files.ramdisk)))?;
        if let Some(layer) = &runtime {
            layer.check_binding(Path::new(APPLE_LAYER))?;
        }
        Ok(runtime)
    }

    async fn admit_apple_guest(
        &self,
        control: &mut UnixStream,
        private: Option<&File>,
    ) -> Result<Option<RuntimeLayer>> {
        use tokio::io::AsyncWriteExt;
        let files = self.apple_files.as_ref().context("missing boot seals")?;
        let runtime = self.verify_guest(files, private)?;
        // Only now may the verified worker configure or start the VM.
        let opcode = match (files.layer.is_some(), files.boot_seed) {
            (false, false) => 0,
            (true, false) => 6,
            (true, true) => 7,
            (false, true) => bail!("VZ boot seed requires a runtime layer"),
        };
        control.write_all(&[opcode]).await?;
        Ok(runtime)
    }
}

// The VMM may keep a descriptor open across a lease. A replacement at the
// original pathname must never stand in for the image the guest used.
struct RuntimeLayer {
    backing: File,
    seal: Seal,
}

impl RuntimeLayer {
    fn open(path: &Path, seal: Seal) -> Result<Self> {
        let mut backing = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)?;
        let mut header = [0; 4];
        backing.read_exact(&mut header)?;
        ensure!(&header == b"hsqs", "expected a SquashFS layer");
        Ok(Self { backing, seal })
    }

    fn check_binding(&self, path: &Path) -> Result<()> {
        let opened = self.backing.metadata()?;
        let current = path.symlink_metadata()?;
        ensure!(
            current.is_file()
                && current.dev() == opened.dev()
                && current.ino() == opened.ino()
                && current.nlink() == 1
                && current.mode() & 0o7777 == 0o400,
            "runtime layer binding changed"
        );
        Ok(())
    }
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
    apple: bool,
    baseline_seal: Option<Seal>,
    apple_layer: Option<RuntimeLayer>,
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
                sleep(Duration::from_millis(if cfg!(target_os = "macos") {
                    1
                } else {
                    15
                }))
                .await;
            }
            Err(e) => return Err(e.into()),
        }
    }
}

fn launch_apple(
    image: &Image,
    trace: bool,
) -> Result<(Child, UnixStream, UnixStream, Option<File>)> {
    use std::os::fd::OwnedFd;
    fn channel() -> Result<(UnixStream, Stdio)> {
        let (local, peer) = std::os::unix::net::UnixStream::pair()?;
        local.set_nonblocking(true)?;
        Ok((
            UnixStream::from_std(local)?,
            Stdio::from(OwnedFd::from(peer)),
        ))
    }
    let (guest, data) = channel()?;
    let (monitor, control) = channel()?;
    let mut worker = Command::new(&image.qemu);
    worker.env_clear();
    let private = if image.apple_boot_seed() {
        let ramdisk = vz::private_ramdisk(&image.dir.join(vz::RAMDISK))?;
        vz::inherit_ramdisk(&mut worker, &ramdisk)?;
        Some(ramdisk)
    } else {
        None
    };
    if trace {
        worker.env("AGENTBOX_TRACE_VZ", "1");
    }
    let child = worker
        .current_dir("vmm")
        .arg(&image.dir)
        .arg(image.vcpus.to_string())
        .arg(image.guest_memory_mib.to_string())
        .arg("--await-image")
        .stdin(data)
        .stdout(control)
        .kill_on_drop(true)
        .spawn()?;
    fs::write(
        "vmm/vmm.pid",
        child.id().context("missing Apple worker pid")?.to_string(),
    )?;
    Ok((child, guest, monitor, private))
}

fn launch(image: &Image, reusable: bool, restore: bool) -> Result<Child> {
    let arm = image.arch == "aarch64";
    let mut machine = String::from(if arm { "virt,gic-version=3" } else { "microvm" });
    if cfg!(target_os = "linux") {
        machine.push_str(",mem-merge=off,dump-guest-core=off");
    }
    ensure!(
        image.guarded.is_none() && image.accel != "hvf-guarded",
        "invalid generic VMM request"
    );
    let mut cmd = Command::new(&image.qemu);
    cmd.args(["-pidfile", "vmm.pid"]);
    cmd.current_dir("vmm")
        .env_clear()
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::inherit())
        .kill_on_drop(true)
        .args([
            "-nodefaults",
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
        ])
        .arg("-kernel")
        .arg(image.dir.join("kernel"))
        .arg("-initrd")
        .arg(image.dir.join("initrd.gz"));
    cmd.args([
        "-device",
        "virtserialport,nr=1,chardev=rpc,name=org.agentbox.rpc",
    ]);
    if restore {
        cmd.arg("-S");
    }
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
        // Snapshot storage is never attached to a guest-visible device.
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

// Pre-tenant RAM only, never a checkpoint taken from a leased instance.
// Keep the immutable source in the daemon. QEMU sees a disposable copy.
pub struct Template {
    bytes: Vec<u8>,
    digest: String,
}

impl Template {
    pub fn capture(dir: &Path, proof: &Proof) -> Result<Self> {
        let digest = proof
            .baseline_sha256
            .clone()
            .context("missing template digest")?;
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(dir.join(BASELINE))?;
        const MAX: u64 = 128 << 20;
        let meta = file.metadata()?;
        ensure!(
            meta.is_file() && (1..=MAX).contains(&meta.len()),
            "invalid template size"
        );
        let mut bytes = Vec::with_capacity(meta.len() as usize);
        file.take(MAX + 1).read_to_end(&mut bytes)?;
        ensure!(
            bytes.len() as u64 == meta.len() && hex::encode(Sha256::digest(&bytes)) == digest,
            "template capture mismatch"
        );
        Ok(Self { bytes, digest })
    }

    pub fn stage(&self, dir: &Path) -> Result<String> {
        use std::io::Write;
        let mut file = OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(0o400)
            .open(dir.join(BASELINE))?;
        file.write_all(&self.bytes)?;
        Ok(self.digest.clone())
    }
}

impl Vm {
    pub async fn boot(
        image: &Image,
        reusable: bool,
        template: Option<&str>,
        progress: &mut Progress,
    ) -> Result<Self> {
        let verified_layer = progress
            .during(Stage::BootVerify, async { image.verify_before_launch() })
            .await?;
        let mut baseline_seal = None;
        if let Some(expected) = template {
            ensure!(
                reusable
                    && image.accel != "apple"
                    && image.network.is_none()
                    && image.tools.is_none(),
                "template requires offline snapshot policy"
            );
            stage_copy(Path::new(BASELINE), Path::new(WORKING))?;
            let digest = if image.uses_apple_guest() {
                let seal = Seal::pin(Path::new(WORKING))?;
                let digest = seal.digest.clone();
                baseline_seal = Some(seal);
                digest
            } else {
                checksum(Path::new(WORKING))?
            };
            ensure!(digest == expected, "template copy mismatch");
        } else if reusable && !image.uses_apple_guest() {
            image.create_state().await?;
        }
        let apple = image.accel == "apple";
        let (child, guest, control, apple_layer) = if apple {
            ensure!(
                !image.hardened && image.network.is_none() && image.tools.is_none(),
                "unsupported Apple VM"
            );
            let trace = progress.trace_vm;
            let (mut child, guest, mut control, private) = progress
                .during(Stage::Launch, async { launch_apple(image, trace) })
                .await?;
            let layer = match progress
                .during(
                    Stage::ImageVerify,
                    image.admit_apple_guest(&mut control, private.as_ref()),
                )
                .await
            {
                Ok(layer) => layer,
                Err(error) => {
                    child
                        .kill()
                        .await
                        .context("retire unadmitted Apple worker")?;
                    return Err(error);
                }
            };
            (child, guest, control, layer)
        } else {
            let mut child = if image.accel == "hvf-guarded" {
                progress
                    .during(
                        Stage::Launch,
                        guarded::launch(image, reusable, template, progress.trace_vm),
                    )
                    .await?
            } else {
                launch(image, reusable, template.is_some())?
            };
            let guest = progress
                .during(Stage::ConnectGuest, connect("vmm/guest.sock", &mut child))
                .await?;
            let control = progress
                .during(Stage::ConnectQmp, connect("vmm/qmp.sock", &mut child))
                .await?;
            (child, guest, control, verified_layer)
        };
        let vm_pid = child.id().context("missing VMM pid")?;
        if image.accel == "hvf-guarded" {
            guarded::check_peer(&guest, vm_pid)?;
            guarded::check_peer(&control, vm_pid)?;
        }
        let guest = BufReader::new(guest);
        let qmp = BufReader::new(control);
        let mut vm = Self {
            child,
            apple,
            baseline_seal,
            apple_layer,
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
        if !apple {
            let greeting: Value = progress
                .during(Stage::Greeting, async {
                    Ok(Decoder::default().receive(&mut vm.qmp).await?)
                })
                .await?;
            ensure!(greeting["QMP"].is_object(), "missing QMP greeting");
            progress
                .during(Stage::Capabilities, vm.qmp("qmp_capabilities", json!({})))
                .await?;
        }
        if image.accel == "kvm" {
            ensure!(
                progress
                    .during(Stage::Accelerator, vm.qmp("query-kvm", json!({})))
                    .await?["enabled"]
                    == true,
                "KVM unavailable"
            );
        }
        if image.accel == "hvf-guarded" {
            // With -S neither an image nor a restored VM can execute before
            // our channels and independent lifetime evidence are present.
            ensure!(guarded_child_present(Path::new("."))?, "missing VMM lock");
            let parked = vm.qmp("query-status", json!({})).await?;
            ensure!(
                parked["running"] == false && parked["status"] == "prelaunch",
                "guarded VM started before admission"
            );
            if template.is_none() {
                vm.check_block_nodes().await?;
                progress.during(Stage::Resume, vm.resume()).await?;
            }
        }
        if let Some(expected) = template {
            progress.during(Stage::Load, vm.snapshot("load")).await?;
            progress.during(Stage::Detach, vm.detach_state()).await?;
            fs::remove_file(WORKING)?;
            vm.proof.baseline_sha256 = Some(expected.into());
            vm.quiet_channel()?;
            progress.during(Stage::Resume, vm.resume()).await?;
        } else {
            vm.prepare_guest(image, reusable, progress).await?;
        }
        vm.initialize(progress).await?;
        progress.during(Stage::Pause, vm.pause()).await?;
        vm.quiet_channel()?;
        Ok(vm)
    }

    async fn prepare_guest(
        &mut self,
        image: &Image,
        reusable: bool,
        progress: &mut Progress,
    ) -> Result<()> {
        let ready: Value = progress
            .during(Stage::Ready, async {
                // Leave room in a normal admission window to retire a stalled
                // accelerator boot and start a different, never-bound VM.
                let receive = self.decoder.receive(&mut self.guest);
                if image.accel == "tcg" {
                    Ok(receive.await?)
                } else {
                    Ok(timeout(Duration::from_secs(22), receive)
                        .await
                        .context("guest init timeout")??)
                }
            })
            .await?;
        let mut expected = json!({"event":"ready","version":GUEST_PROTOCOL});
        if image.uses_apple_guest() {
            expected["reconnect"] = true.into();
            expected["runtime_layer"] = self.apple_layer.is_some().into();
            if image.apple_boot_seed() {
                expected["vz_boot_seed"] = 1.into();
            }
        }
        ensure!(ready == expected, "invalid guest handshake");
        progress
            .during(Stage::PrepareWrite, async {
                Ok(send(
                    self.guest.get_mut(),
                    &json!({"op":"prepare","version":GUEST_PROTOCOL}),
                )
                .await?)
            })
            .await?;
        let prepared: Value = progress
            .during(Stage::Prepared, async {
                Ok(self.decoder.receive(&mut self.guest).await?)
            })
            .await?;
        let mut expected = json!({"event":"prepared","version":GUEST_PROTOCOL});
        if let Some(role) = &image.tools {
            ensure!(!reusable, "tool images need a private lease");
            expected["tools"] = json!(role);
        }
        ensure!(prepared == expected, "guest preparation failed");
        self.quiet_channel()?;
        if reusable {
            // QEMU needs a running guest for the virtio settling interval.
            // VZ has an independent control socket. No one consumes guest
            // bytes during pause/save, so queued data or EOF remains visible
            // at the post-save check. Never seal a noisy channel.
            let quiet_until = tokio::time::Instant::now() + Duration::from_millis(50);
            let guarded = image.accel == "hvf-guarded";
            if !self.apple {
                self.require_silence(quiet_until).await?;
            }
            progress.during(Stage::Pause, self.pause()).await?;
            self.quiet_channel()?;
            let state = if self.apple {
                progress
                    .during(Stage::Save, self.apple_control(&[3]))
                    .await?;
                self.require_silence(quiet_until).await?;
                APPLE_STATE
            } else {
                if guarded {
                    progress
                        .during(Stage::Attach, self.create_guarded_state())
                        .await?;
                }
                progress.during(Stage::Save, self.snapshot("save")).await?;
                progress.during(Stage::Detach, self.detach_state()).await?;
                WORKING
            };
            if image.uses_apple_guest() {
                let seal = progress
                    .during(Stage::Seal, async {
                        stage_copy(Path::new(state), Path::new(BASELINE))?;
                        Seal::pin(Path::new(BASELINE))
                    })
                    .await?;
                self.proof.baseline_sha256 = Some(seal.digest.clone());
                self.baseline_seal = Some(seal);
            } else {
                self.proof.baseline_sha256 =
                    Some(copy_state(Path::new(state), Path::new(BASELINE))?);
            }
            fs::set_permissions(BASELINE, fs::Permissions::from_mode(0o400))?;
            fs::remove_file(state)?;
            self.quiet_channel()?;
            progress.during(Stage::Resume, self.resume()).await?;
        }
        Ok(())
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

    async fn apple_control(&mut self, command: &[u8]) -> Result<()> {
        use tokio::io::AsyncWriteExt;
        self.qmp.get_mut().write_all(command).await?;
        self.apple_ack().await
    }

    async fn apple_ack(&mut self) -> Result<()> {
        use tokio::io::AsyncReadExt;
        let mut reply = [0; 3];
        self.qmp.read_exact(&mut reply).await?;
        ensure!(&reply == b"ok\n", "Apple VM transition failed");
        Ok(())
    }

    pub async fn pause(&mut self) -> Result<()> {
        if self.apple {
            return self.apple_control(&[1]).await;
        }
        self.qmp("stop", json!({})).await?;
        let status = self.qmp("query-status", json!({})).await?;
        ensure!(
            status["status"] == "paused" && status["running"] == false,
            "VM not paused"
        );
        Ok(())
    }
    pub async fn resume(&mut self) -> Result<()> {
        if self.apple {
            return self.apple_control(&[2]).await;
        }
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
        self.finish_job(&job).await
    }

    async fn finish_job(&mut self, job: &str) -> Result<()> {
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
            sleep(Duration::from_millis(if cfg!(target_os = "macos") {
                1
            } else {
                15
            }))
            .await;
        }
    }

    // With vCPUs parked and the port quiet, initialize a new, unconnected
    // scratch image inside the same confinement. No second host utility.
    async fn create_guarded_state(&mut self) -> Result<()> {
        File::create_new(WORKING)?;
        self.qmp(
            "blockdev-add",
            json!({"driver":"file","node-name":"scratch","filename":"state.qcow2"}),
        )
        .await?;
        self.qmp(
            "blockdev-create",
            json!({"job-id":"abx-create","options":{
                "driver":"qcow2","file":"scratch","size":16<<20
            }}),
        )
        .await?;
        self.finish_job("abx-create").await?;
        self.qmp("blockdev-del", json!({"node-name":"scratch"}))
            .await?;
        self.attach_state().await
    }

    async fn attach_state(&mut self) -> Result<()> {
        self.qmp(
            "blockdev-add",
            json!({"node-name":"state","driver":"qcow2",
                "file":{"driver":"file","filename":"state.qcow2"}}),
        )
        .await?;
        Ok(())
    }

    // No state node is left open while the lease is active. This also
    // flushes the qcow2 metadata before taking the integrity measurement.
    async fn detach_state(&mut self) -> Result<()> {
        self.qmp("blockdev-del", json!({"node-name":"state"}))
            .await?;
        self.check_block_nodes().await
    }

    async fn check_block_nodes(&mut self) -> Result<()> {
        let nodes = self
            .qmp("query-named-block-nodes", json!({"flat":true}))
            .await?;
        let layer_size = if let Some(layer) = &self.apple_layer {
            layer.check_binding(Path::new(APPLE_LAYER))?;
            Some(layer.backing.metadata()?.len())
        } else {
            None
        };
        guarded::verify_nodes(&nodes, layer_size)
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

    async fn require_silence(&mut self, until: tokio::time::Instant) -> Result<()> {
        ensure!(
            tokio::time::timeout_at(until, self.guest.fill_buf())
                .await
                .is_err(),
            "guest channel not quiet during snapshot"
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

    async fn reconnected(&mut self) -> Result<()> {
        let reply: Value = self.decoder.receive(&mut self.guest).await?;
        ensure!(
            reply == json!({"event":"ready","version":GUEST_PROTOCOL,"restored":true}),
            "invalid restored port greeting"
        );
        self.quiet_channel()
    }

    pub async fn reset(&mut self, progress: &mut Progress) -> Result<()> {
        self.quiet_channel().context(Stage::BeforeRestore)?;
        // Overlap VZ stop with the independent copy and hash. Restore is a
        // separate command, sent only after both checks have succeeded.
        if self.apple {
            use tokio::io::AsyncWriteExt;
            self.qmp.get_mut().write_all(&[4]).await?;
        }
        let state = if self.apple { APPLE_STATE } else { WORKING };
        let state = Path::new(state);
        progress
            .during(Stage::Copy, async {
                stage_copy(Path::new(BASELINE), state)
            })
            .await?;
        let digest = if let Some(seal) = &self.baseline_seal {
            let mut checks = vec![(state, seal)];
            if let Some(layer) = &self.apple_layer {
                checks.push((Path::new(APPLE_LAYER), &layer.seal));
            }
            progress
                .during(Stage::Digest, async {
                    seal::verify(&checks)?;
                    if let Some(layer) = &self.apple_layer {
                        layer.check_binding(Path::new(APPLE_LAYER))?;
                    }
                    Ok(())
                })
                .await?;
            seal.digest.clone()
        } else {
            ensure!(!self.apple, "missing VZ snapshot seal");
            checksum(state).context(Stage::Digest)?
        };
        if self.proof.baseline_sha256.as_ref() != Some(&digest) {
            return Err(anyhow::anyhow!(
                "restore copy does not match original baseline"
            ))
            .context(Stage::Digest);
        }
        if self.apple {
            progress.during(Stage::StopAck, self.apple_ack()).await?;
            progress
                .during(Stage::Load, self.apple_control(&[5]))
                .await?;
        } else {
            progress.during(Stage::Attach, self.attach_state()).await?;
            progress.during(Stage::Load, self.snapshot("load")).await?;
            progress.during(Stage::Detach, self.detach_state()).await?;
        }
        fs::remove_file(state).context(Stage::Unlink)?;
        self.quiet_channel().context(Stage::AfterRestore)?;
        progress.during(Stage::Resume, self.resume()).await?;
        if self.apple {
            // VZ can finish resume before PID 1 observes the port hangup.
            // Never queue a nonce for a file descriptor about to be closed.
            progress
                .during(Stage::Reconnect, self.reconnected())
                .await?;
        }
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
            if self.apple {
                use tokio::io::AsyncWriteExt;
                let _ = self.qmp.get_mut().shutdown().await;
            } else {
                let _ = timeout(Duration::from_secs(1), self.qmp("quit", json!({}))).await;
            }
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

    #[test]
    fn runtime_layer_changes_identity_and_never_replaces_an_open_device() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let device = dir.path().join(APPLE_LAYER);
        let worker = dir.path().join("worker");
        fs::write(&worker, b"worker")?;
        fs::write(dir.path().join("kernel"), b"kernel")?;
        fs::write(dir.path().join("initrd.gz"), b"ramdisk")?;
        let base = image_id(dir.path())?;
        assert!(BootFiles::pin(dir.path(), &worker, true, false).is_err());
        let mut data = [0; 4096];
        data[..4].copy_from_slice(b"hsqs");
        fs::write(&device, data)?;
        let (plain, _, files) = BootFiles::pin(dir.path(), &worker, false, false)?;
        assert_eq!(plain, base);
        assert!(files.layer.is_none());
        let (layered, _, files) = BootFiles::pin(dir.path(), &worker, true, false)?;
        assert_ne!(layered, plain);
        let layer = RuntimeLayer::open(&device, files.layer.unwrap())?;
        fs::set_permissions(&device, fs::Permissions::from_mode(0o400))?;
        layer.check_binding(&device)?;
        let alias = dir.path().join("alias");
        fs::hard_link(&device, &alias)?;
        assert!(layer.check_binding(&device).is_err());
        fs::remove_file(alias)?;
        fs::rename(&device, dir.path().join("old"))?;
        fs::write(&device, data)?;
        fs::set_permissions(&device, fs::Permissions::from_mode(0o400))?;
        seal::verify(&[(&device, &layer.seal)])?;
        assert!(layer.check_binding(&device).is_err());
        Ok(())
    }

    #[test]
    fn template_requires_matching_proof_and_exclusive_destination() -> Result<()> {
        let source = tempfile::tempdir()?;
        let other = tempfile::tempdir()?;
        let path = source.path().join(BASELINE);
        fs::write(&path, b"clean")?;
        let mut proof = Proof {
            vm_pid: 10,
            generation: 0,
            boot_id: id(),
            guest_identity: id(),
            verification: id(),
            baseline_sha256: None,
        };
        assert!(Template::capture(source.path(), &proof).is_err());
        proof.baseline_sha256 = Some(checksum(&path)?);
        let template = Template::capture(source.path(), &proof)?;
        fs::write(&path, b"dirty")?;
        assert!(Template::capture(source.path(), &proof).is_err());
        let expected = template.stage(other.path())?;
        assert!(template.stage(other.path()).is_err());
        let staged = other.path().join(BASELINE);
        assert_eq!(fs::read(&staged)?, b"clean");
        assert_eq!(checksum(&staged)?, expected);
        assert!(copy_state(&staged, &path).is_err());
        assert_eq!(fs::read(&path)?, b"dirty");
        Ok(())
    }

    async fn test_channels() -> Result<(Vm, UnixStream)> {
        // Only the data channel is used. Do not boot a VMM or leave a child running.
        let mut child = Command::new("true").spawn()?;
        child.wait().await?;
        let (guest, peer) = UnixStream::pair()?;
        let (qmp, _monitor) = UnixStream::pair()?;
        let vm = Vm {
            child,
            apple: false,
            baseline_seal: None,
            apple_layer: None,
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
        Ok((vm, peer))
    }

    #[tokio::test]
    async fn restored_port_requires_one_distinct_greeting() -> Result<()> {
        let greeting = json!({"event":"ready","version":GUEST_PROTOCOL,"restored":true});
        let (mut vm, mut peer) = test_channels().await?;
        send(
            &mut peer,
            &json!({"event":"ready","version":GUEST_PROTOCOL}),
        )
        .await?;
        assert!(vm.reconnected().await.is_err());
        let (mut vm, mut peer) = test_channels().await?;
        send(&mut peer, &greeting).await?;
        send(&mut peer, &greeting).await?;
        assert!(vm.reconnected().await.is_err());
        let (mut vm, mut peer) = test_channels().await?;
        send(&mut peer, &greeting).await?;
        vm.reconnected().await?;
        Ok(())
    }

    #[tokio::test]
    async fn queued_data_and_eof_fail_even_after_the_save_deadline() -> Result<()> {
        use tokio::io::AsyncWriteExt;
        let (mut vm, mut peer) = test_channels().await?;
        let deadline = tokio::time::Instant::now();
        vm.require_silence(deadline).await?;
        peer.write_all(b"unexpected").await?;
        assert!(vm.require_silence(deadline).await.is_err());
        // Send an explicit FIN. Dropping the last user-space handle need
        // not synchronously deliver EOF to the kernel's other endpoint.
        let (mut vm, mut peer) = test_channels().await?;
        peer.shutdown().await?;
        assert!(vm.require_silence(deadline).await.is_err());
        let (mut vm, peer) = test_channels().await?;
        drop(peer);
        timeout(Duration::from_secs(1), vm.guest.get_ref().readable()).await??;
        assert!(vm.require_silence(deadline).await.is_err());
        Ok(())
    }

    #[tokio::test]
    async fn stale_online_reply_cannot_unlock_verification() -> Result<()> {
        let (mut vm, peer) = test_channels().await?;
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

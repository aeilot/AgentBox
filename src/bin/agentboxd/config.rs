//! Operator configuration and credentials. No tenant supplies a host path.
use crate::catalog::Catalog;
use crate::vm::{self, Image};
use agentbox::protocol::{Error, id};
use anyhow::{Context, Result, bail, ensure};
use clap::{Args, Parser, Subcommand, ValueEnum};
use nix::unistd::Uid;
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    io::Write,
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
};

#[derive(Parser)]
#[command(version, about = "AgentBox single-host runtime")]
pub struct Cli {
    #[command(subcommand)]
    pub command: Action,
}

#[derive(Subcommand)]
pub enum Action {
    /// Issue a local bearer credential. The output file must not exist.
    Provision {
        #[arg(long)]
        state_dir: PathBuf,
        #[arg(long)]
        principal: String,
        #[arg(long)]
        out: PathBuf,
        /// Allow this credential to request the host's cross-group pool.
        #[arg(long)]
        global: bool,
        /// Also permit the snapshot strategy. A global-only grant is single-use only.
        #[arg(long, requires = "global")]
        allow_snapshot_reuse: bool,
        /// Permit one named, operator-defined network. Repeat for separate policies.
        #[arg(long = "allow-network", value_name = "NAME")]
        networks: Vec<String>,
        /// Permit configuring and allocating Groups with custom cgroup settings.
        #[arg(long)]
        allow_resource_policy: bool,
    },
    /// Remove a credential. On hardened Linux its active leases are fenced too.
    Revoke {
        #[arg(long)]
        state_dir: PathBuf,
        #[arg(long)]
        token_file: PathBuf,
    },
    /// Block new pool admissions and retire inventory as existing leases finish.
    PoolDrain {
        #[arg(long)]
        state_dir: PathBuf,
    },
    /// Fence all global slots, including active leases. Private slots keep running.
    PoolPause {
        #[arg(long)]
        state_dir: PathBuf,
    },
    /// Re-enable the configured policy only after all previous global slots have gone.
    PoolResume {
        #[arg(long)]
        state_dir: PathBuf,
    },
    /// Read the current warm inventory, thresholds and recent failures without scanning history.
    PoolStatus {
        #[arg(long)]
        state_dir: PathBuf,
        /// Print bounded, tenant-free Prometheus text instead of the default JSON.
        #[arg(long)]
        prometheus: bool,
    },
    /// Inspect private accounting records as the service owner.
    Audit {
        #[arg(long)]
        state_dir: PathBuf,
        #[arg(long, default_value_t = 0)]
        after: u64,
    },
    /// Check the persistent ledger and print host reservation and settlement totals.
    Inspect {
        #[arg(long)]
        state_dir: PathBuf,
    },
    /// Validate the host and print the resolved policy without launching a VM.
    Doctor(Options),
    /// Listen for authenticated Group SDK connections.
    Serve(Options),
    #[command(hide = true)]
    Shim,
    #[command(hide = true)]
    Guard,
}

#[derive(Clone, Copy, ValueEnum)]
pub enum Accel {
    Kvm,
    Hvf,
    /// Apple Silicon, offline guest, QEMU under a mandatory host sandbox.
    HvfGuarded,
    Apple,
    Tcg,
}

#[derive(Args)]
pub struct Options {
    #[arg(long)]
    pub state_dir: PathBuf,
    #[arg(long)]
    pub socket: PathBuf,
    #[arg(long)]
    image_dir: PathBuf,
    /// Trusted digest from build_guest.py. Required outside development.
    #[arg(long)]
    image_digest: Option<String>,
    #[arg(long,default_value=std::env::consts::ARCH)]
    arch: String,
    #[arg(long)]
    qemu: Option<PathBuf>,
    /// Expected lowercase SHA-256 of qemu-system-aarch64 for hvf-guarded.
    #[arg(long)]
    hvf_qemu_sha256: Option<String>,
    /// Independently installed GuardedHVF protocol-1 binary.
    #[arg(long)]
    hvf_backend: Option<PathBuf>,
    /// Expected SHA-256 from the approved GuardedHVF build.
    #[arg(long)]
    hvf_backend_sha256: Option<String>,
    /// Approved GuardedHVF identity covering QEMU and its Mach-O imports.
    #[arg(long)]
    hvf_runtime_sha256: Option<String>,
    /// Approved hash of the host build, policy and system loader profile.
    #[arg(long)]
    hvf_policy_sha256: Option<String>,
    /// Dedicated Apple Silicon host. Exclusive offline VMs, destroy after each lease.
    #[arg(long, conflicts_with_all = ["dev", "allow_snapshot_reuse", "template_pool"], requires_all = ["qemu", "hvf_policy_sha256"])]
    hvf_managed: bool,
    /// Signed native VZ or Containerization worker for --accel apple.
    #[arg(long)]
    apple_worker: Option<PathBuf>,
    /// Attach the pinned read-only runtime.sqfs from the Apple image directory.
    #[arg(long, requires = "image_digest")]
    apple_runtime_layer: bool,
    /// Require the native VZ boot-seed worker, Linux image and PID 1 handshake.
    #[arg(long, requires_all = ["apple_worker", "apple_runtime_layer"])]
    apple_boot_seed: bool,
    #[arg(long)]
    qemu_img: Option<PathBuf>,
    #[arg(long, value_enum, default_value = "kvm")]
    accel: Accel,
    /// Permit software emulation or native macOS testing without cgroup enforcement.
    #[arg(long)]
    dev: bool,
    /// Enable same-process snapshot rollback for controlled testing only.
    #[arg(long)]
    allow_snapshot_reuse: bool,
    /// Restore new primary snapshot-pool VMs from a verified pre-tenant image.
    #[arg(long, requires = "allow_snapshot_reuse")]
    template_pool: bool,
    /// Target number of ready global VMs. Without snapshot reuse these are single-use.
    #[arg(long, default_value_t = 0, value_parser=clap::value_parser!(u32).range(0..=256))]
    warm_target: u32,
    /// Stop admitting new work below this free-space watermark. Leave room for cleanup.
    #[arg(long, default_value_t = 128, value_parser=clap::value_parser!(u64).range(1..=1_099_511_627_776))]
    min_free_mib: u64,
    /// Maintain this much MemAvailable on Linux. Zero disables this extra admission check.
    #[arg(long,default_value_t=0,value_parser=clap::value_parser!(u64).range(0..=1_099_511_627_776))]
    min_available_memory_mib: u64,
    /// Limit total live Group object payloads. Separate from the disk watermarks.
    #[arg(long, default_value_t = 1024, value_parser=clap::value_parser!(u64).range(1..=1_048_576))]
    artifact_budget_mib: u64,
    /// Committed and staged Group workspaces have their own host budget.
    #[arg(long, default_value_t = 1024, value_parser=clap::value_parser!(u64).range(1..=1_048_576))]
    workspace_budget_mib: u64,
    /// Total bytes of distinct persistent volume blocks, in MiB.
    #[arg(long, default_value_t = 1024, value_parser=clap::value_parser!(u64).range(1..=1_048_576))]
    volume_budget_mib: u64,
    /// Retire an instance after this many successful restores.
    #[arg(long, default_value_t = 1000, value_parser=clap::value_parser!(u64).range(1..=1_000_000))]
    max_snapshot_resets: u64,
    #[arg(long, default_value_t = 3, value_parser=clap::value_parser!(u32).range(1..=256))]
    max_slots: u32,
    /// Total budget for the slot leaves, excluding the daemon and system reserve.
    #[arg(long,default_value_t=2304,value_parser=clap::value_parser!(u64).range(640..=1_048_576))]
    host_memory_mib: u64,
    /// Total CPU reservation for all live slots, including idle pool inventory.
    /// Defaults to max-slots.
    #[arg(long, value_parser=clap::value_parser!(u64).range(1..=4096))]
    host_vcpus: Option<u64>,
    /// Operator-controlled JSON list of additional approved offline profiles.
    #[arg(long)]
    profiles_file: Option<PathBuf>,
    /// Each reservation includes 512 MiB of guest RAM and VMM overhead.
    #[arg(long,default_value_t=768,value_parser=clap::value_parser!(u64).range(640..=4096))]
    slot_memory_mib: u64,
    #[arg(long,default_value_t=300,value_parser=clap::value_parser!(u32).range(5..=86400))]
    idle_s: u32,
    /// Delegated, empty cgroup v2 subtree with cpu, memory and pids enabled.
    #[arg(long)]
    cgroup_root: Option<PathBuf>,
}

pub struct Config {
    pub state: PathBuf,
    pub socket: PathBuf,
    pub catalog: Catalog,
    pub template: Option<std::sync::OnceLock<vm::Template>>,
    pub host_vcpus: u64,
    pub host_mib: u64,
    pub pool: Pool,
    pub slots: usize,
    pub min_free_mib: u64,
    pub min_available_memory_mib: u64,
    pub artifact_budget_bytes: u64,
    pub workspace_budget_bytes: u64,
    pub volume_budget_bytes: u64,
    pub idle_s: u32,
    pub cgroup: Option<PathBuf>,
}

#[derive(Debug, Copy, Clone, serde::Serialize)]
pub struct Pool {
    pub target: usize,
    pub max_resets: u64,
}

impl Pool {
    pub fn configured(self) -> bool {
        self.target > 0 || self.max_resets > 0
    }
    pub fn strategy(self) -> &'static str {
        if self.max_resets > 0 {
            "snapshot"
        } else if self.target > 0 {
            "replace"
        } else {
            "off"
        }
    }
    /// A single-use VM never returns to the inventory, so its replacement can
    /// start with the lease. A snapshot VM is expected back after its reset.
    pub fn refills_on_claim(self) -> bool {
        self.target > 0 && self.max_resets == 0
    }
}

impl Config {
    pub fn pool_enabled(&self) -> bool {
        self.pool.configured() && !pool_paused(&self.state)
    }
    pub fn pool_admitting(&self) -> bool {
        self.pool_enabled() && !pool_draining(&self.state)
    }
    pub fn storage_pressure(&self) -> Result<bool> {
        Ok(space(&self.state)?.low(self.min_free_mib, self.min_free_inodes()))
    }
    pub fn min_free_inodes(&self) -> u64 {
        // Allow a full refill (directories, locks, sockets, log, PID and
        // qcow2 files) plus room for ledger and operator metadata.
        16 + 12 * self.slots as u64
    }
}

pub struct Space {
    pub mib: u64,
    pub inodes: Option<u64>,
}
impl Space {
    pub fn low(&self, min_mib: u64, min_inodes: u64) -> bool {
        self.mib < min_mib || self.inodes.is_some_and(|n| n < min_inodes)
    }
}

/// Use available blocks for the service UID. Reserved blocks are not usable
/// by an unprivileged writer. Slots may reside on another volume.
pub fn space(state: &Path) -> Result<Space> {
    fn available(path: &Path) -> Result<Space> {
        let fs = nix::sys::statvfs::statvfs(path)?;
        let bytes = u128::from(fs.blocks_available()) * u128::from(fs.fragment_size());
        // Some filesystems have no fixed inode budget (e.g. unlimited tmpfs).
        #[allow(clippy::useless_conversion, reason = "fsfilcnt_t is 32 bits on macOS")]
        let inodes = (fs.files() > 0).then(|| u64::from(fs.files_available()));
        Ok(Space {
            mib: (bytes / (1024 * 1024)).try_into()?,
            inodes,
        })
    }
    let ledger = available(state)?;
    let slots = available(&state.join("slots"))?;
    Ok(Space {
        mib: ledger.mib.min(slots.mib),
        inodes: ledger.inodes.into_iter().chain(slots.inodes).min(),
    })
}

fn binary(path: Option<PathBuf>, default: &str) -> Result<PathBuf> {
    let path = match path {
        Some(path) => path,
        None => env::split_paths(&env::var_os("PATH").unwrap_or_default())
            .map(|dir| dir.join(default))
            .find(|p| p.is_file())
            .with_context(|| format!("{default} missing from PATH"))?,
    };
    let file = path.canonicalize()?;
    let meta = file.metadata()?;
    ensure!(
        meta.is_file() && meta.mode() & 0o111 != 0,
        "not an executable file: {}",
        file.display()
    );
    Ok(file)
}

pub fn private(dir: &Path) -> Result<PathBuf> {
    if !dir.try_exists()? {
        fs::DirBuilder::new().mode(0o700).create(dir)?;
    }
    let meta = dir.symlink_metadata()?;
    ensure!(
        meta.is_dir() && meta.uid() == Uid::effective().as_raw() && meta.mode() & 0o077 == 0,
        "need a private directory owned by the service account: {}",
        dir.display()
    );
    Ok(dir.canonicalize()?)
}

impl Options {
    pub fn resolve(self) -> Result<Config> {
        let state = private(&self.state_dir)?;
        let slots = private(&state.join("slots"))?;
        ensure!(
            slots.join(id()).join("shim.sock").as_os_str().len() < 104,
            "use a shorter state directory"
        );
        let parent = self
            .socket
            .parent()
            .context("missing socket parent")?
            .canonicalize()?;
        let meta = parent.metadata()?;
        ensure!(
            meta.uid() == Uid::effective().as_raw() && meta.mode() & 0o022 == 0,
            "socket directory must be service-owned and not group/world writable"
        );
        let socket = parent.join(self.socket.file_name().context("invalid socket path")?);
        ensure!(socket.as_os_str().len() < 104, "socket path too long");
        let arch = self.arch;
        ensure!(
            arch == "aarch64" || arch == "x86_64",
            "unsupported guest architecture"
        );
        let accel = match self.accel {
            Accel::Kvm => {
                ensure!(
                    cfg!(target_os = "linux") && arch == env::consts::ARCH,
                    "KVM requires native Linux"
                );
                fs::OpenOptions::new()
                    .read(true)
                    .write(true)
                    .open("/dev/kvm")
                    .context("KVM unavailable")?;
                "kvm"
            }
            Accel::Hvf if self.dev && cfg!(target_os = "macos") && arch == env::consts::ARCH => {
                "hvf"
            }
            Accel::HvfGuarded
                if (self.dev || self.hvf_managed)
                    && cfg!(all(target_os = "macos", target_arch = "aarch64"))
                    && arch == "aarch64" =>
            {
                ensure!(
                    !Uid::effective().is_root()
                        && self.cgroup_root.is_none()
                        && self.profiles_file.is_none()
                        && self.image_digest.is_some()
                        && self.qemu_img.is_none()
                        && self.hvf_qemu_sha256.is_some()
                        && self.hvf_backend.is_some()
                        && self.hvf_backend_sha256.is_some()
                        && self.hvf_policy_sha256.is_some()
                        && self.hvf_runtime_sha256.is_some(),
                    "hvf-guarded requires an unprivileged offline primary image and explicit guest, backend, QEMU, runtime and host policy pins"
                );
                if self.hvf_managed {
                    ensure!(
                        !self.dev
                            && !self.allow_snapshot_reuse
                            && !self.template_pool
                            && self.qemu.is_some()
                            && self.min_available_memory_mib == 0,
                        "managed HVF requires explicit QEMU, single-use VMs and no Linux memory flags"
                    );
                }
                "hvf-guarded"
            }
            Accel::Apple
                if self.dev
                    && cfg!(all(target_os = "macos", target_arch = "aarch64"))
                    && arch == "aarch64" =>
            {
                ensure!(
                    (!self.allow_snapshot_reuse || self.template_pool)
                        && self.profiles_file.is_none()
                        && self.qemu.is_none()
                        && self.qemu_img.is_none(),
                    "Apple requires the offline primary image and --template-pool for snapshot reuse"
                );
                "apple"
            }
            Accel::Tcg if self.dev => "tcg",
            _ => bail!("unsupported accelerator or missing explicit --dev"),
        };
        ensure!(
            accel == "hvf-guarded"
                || (!self.hvf_managed
                    && self.hvf_policy_sha256.is_none()
                    && self.hvf_qemu_sha256.is_none()
                    && self.hvf_backend.is_none()
                    && self.hvf_backend_sha256.is_none()
                    && self.hvf_runtime_sha256.is_none()),
            "HVF pins require --accel hvf-guarded"
        );
        let cgroup = self.cgroup_root.map(|p| p.canonicalize()).transpose()?;
        // Only the Linux path supplies cgroups, Landlock and the VMM watchdog.
        let hardened = !self.dev && !self.hvf_managed;
        let scoped = hardened && (self.warm_target > 0 || self.allow_snapshot_reuse);
        if hardened {
            #[cfg(target_os = "linux")]
            crate::linux::check(scoped)?;
            ensure!(
                !Uid::effective().is_root(),
                "run agentboxd as an unprivileged user"
            );
            ensure!(cgroup.is_some(), "a delegated cgroup v2 root is required");
            ensure!(
                self.image_digest.is_some(),
                "provide a trusted --image-digest"
            );
        }
        if let Some(root) = &cgroup {
            crate::limits::check_root(root)?;
        }
        let dir = self.image_dir.canonicalize()?;
        let qemu = if accel == "apple" {
            binary(self.apple_worker, "AgentBoxApple")?
        } else {
            ensure!(
                self.apple_worker.is_none()
                    && (!self.apple_runtime_layer || accel == "hvf-guarded"),
                "only apple uses --apple-worker, runtime layer requires apple or hvf-guarded"
            );
            binary(self.qemu, &format!("qemu-system-{arch}"))?
        };
        let qemu_img = if self.allow_snapshot_reuse && !matches!(accel, "apple" | "hvf-guarded") {
            binary(self.qemu_img, "qemu-img")?
        } else {
            PathBuf::new()
        };
        ensure!(
            !self.apple_boot_seed || (accel == "apple" && self.apple_runtime_layer),
            "boot seeding requires native VZ with a pinned runtime layer"
        );
        let (digest, qemu_sha256, apple_files) = if matches!(accel, "apple" | "hvf-guarded") {
            let (digest, worker, files) =
                vm::BootFiles::pin(&dir, &qemu, self.apple_runtime_layer, self.apple_boot_seed)?;
            (digest, worker, Some(files))
        } else {
            (vm::image_id(&dir)?, vm::checksum(&qemu)?, None)
        };
        ensure!(
            self.image_digest.as_ref().is_none_or(|v| v == &digest),
            "guest digest mismatch"
        );
        ensure!(
            self.hvf_qemu_sha256
                .as_ref()
                .is_none_or(|v| v == &qemu_sha256),
            "guarded QEMU digest mismatch"
        );
        let qemu_img_sha256 = (self.allow_snapshot_reuse
            && !matches!(accel, "apple" | "hvf-guarded"))
        .then(|| vm::checksum(&qemu_img))
        .transpose()?;
        let guarded = if accel == "hvf-guarded" {
            Some(vm::GuardedBackend::admit(
                binary(self.hvf_backend, "guarded-hvf")?,
                self.hvf_backend_sha256.context("missing backend digest")?,
                &qemu,
                &qemu_sha256,
                self.hvf_runtime_sha256
                    .as_deref()
                    .context("missing runtime digest")?,
                self.hvf_policy_sha256
                    .as_deref()
                    .context("missing policy digest")?,
                self.hvf_managed,
            )?)
        } else {
            None
        };
        let image = Image {
            guarded,
            network: None,
            tools: None,
            vcpus: 1,
            guest_memory_mib: 512,
            arch,
            dir,
            digest,
            qemu,
            qemu_img,
            qemu_sha256,
            apple_files,
            qemu_img_sha256,
            accel: accel.into(),
            hardened,
            scoped,
        };
        let host_vcpus = self.host_vcpus.unwrap_or(u64::from(self.max_slots));
        let slot_limit = host_vcpus.min(u64::from(self.max_slots));
        let capacity = (self.host_memory_mib / self.slot_memory_mib).min(slot_limit);
        ensure!(capacity > 0, "host budget smaller than one VM");
        ensure!(
            u64::from(self.warm_target) <= capacity,
            "warm target exceeds host capacity"
        );
        let pool = Pool {
            target: self.warm_target as usize,
            max_resets: if self.allow_snapshot_reuse {
                self.max_snapshot_resets
            } else {
                0
            },
        };
        let catalog = Catalog::load(
            image,
            self.slot_memory_mib,
            self.profiles_file.as_deref(),
            cgroup.as_deref(),
            pool,
            self.idle_s,
        )?;
        ensure!(
            catalog
                .all()
                .all(|m| u64::from(m.image.vcpus) <= host_vcpus
                    && m.slot_mib <= self.host_memory_mib),
            "profile exceeds host limits"
        );
        for machine in catalog.all() {
            if let Some(policy) = &machine.image.network {
                policy.validate(&state, &socket)?;
            }
        }
        let min_mib = catalog.all().map(|m| m.slot_mib).min().unwrap();
        ensure!(
            self.min_available_memory_mib == 0
                || crate::pressure::Headroom::read(self.min_available_memory_mib)
                    .available
                    .is_some(),
            "memory watermark requires Linux MemAvailable"
        );
        Ok(Config {
            // VZ templates are bound to one machine identifier.
            template: (self.template_pool && accel != "apple").then(Default::default),
            volume_budget_bytes: self.volume_budget_mib * 1048576,
            state,
            socket,
            catalog,
            pool,
            slots: (self.host_memory_mib / min_mib).min(slot_limit) as usize,
            host_vcpus,
            host_mib: self.host_memory_mib,
            min_free_mib: self.min_free_mib,
            min_available_memory_mib: self.min_available_memory_mib,
            artifact_budget_bytes: self.artifact_budget_mib * 1_048_576,
            workspace_budget_bytes: self.workspace_budget_mib * 1_048_576,
            idle_s: self.idle_s,
            cgroup,
        })
    }
}

#[derive(serde::Serialize, serde::Deserialize)]
pub struct Identity {
    pub principal: String,
    pub global: bool,
    // Older grants have no snapshot consent. Never broaden them during an upgrade.
    #[serde(default)]
    pub snapshot: bool,
    #[serde(default)]
    pub networks: Vec<String>,
    #[serde(default)]
    pub allow_resource_policy: bool,
}

impl Identity {
    pub fn allows(&self, pool: Pool) -> bool {
        self.global && pool.configured() && (pool.max_resets == 0 || self.snapshot)
    }
}

pub fn credential_id(token: &str) -> Result<[u8; 32]> {
    ensure!(
        token.len() == 64 && token.bytes().all(|c| c.is_ascii_hexdigit()),
        Error::denied()
    );
    Ok(Sha256::digest(token.as_bytes()).into())
}
fn credential(state: &Path, token: &str) -> Result<PathBuf> {
    Ok(state
        .join("credentials")
        .join(hex::encode(credential_id(token)?)))
}

pub fn authenticate(state: &Path, token: &str) -> Result<Identity> {
    let path = credential(state, token)?;
    let file = open_grant(&path).map_err(|_| Error::denied())?;
    Ok(serde_json::from_reader(file).map_err(|_| Error::denied())?)
}

pub fn open_grant(path: &Path) -> Result<fs::File> {
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    validate_grant(&file)?;
    Ok(file)
}

pub fn validate_grant(file: &fs::File) -> Result<()> {
    let meta = file.metadata()?;
    ensure!(
        meta.is_file()
            && meta.uid() == Uid::effective().as_raw()
            && meta.nlink() == 1
            && meta.mode() & 0o077 == 0
            && (1..=1024).contains(&meta.len()),
        "credential revoked or insecure"
    );
    Ok(())
}

fn new_private(path: &Path, data: &[u8]) -> Result<()> {
    let mut file = fs::OpenOptions::new()
        .create_new(true)
        .mode(0o600)
        .write(true)
        .open(path)?;
    file.write_all(data)?;
    file.sync_all()?;
    Ok(())
}
pub fn provision(state: &Path, identity: Identity, out: &Path) -> Result<()> {
    crate::validate::label(&identity.principal)?;
    ensure!(identity.networks.len() <= 8, "at most eight network grants");
    for name in &identity.networks {
        crate::network::name(name)?;
    }
    ensure!(
        !identity.snapshot || identity.global,
        "snapshot consent requires a global grant"
    );
    let state = private(state)?;
    private(&state.join("credentials"))?;
    let token = format!("{}{}", id(), id());
    new_private(out, format!("{token}\n").as_bytes())?;
    new_private(
        &credential(&state, &token)?,
        &serde_json::to_vec(&identity)?,
    )?;
    fs::File::open(state.join("credentials"))?.sync_all()?;
    fs::File::open(&state)?.sync_all()?;
    Ok(())
}
pub fn revoke(state: &Path, token: &Path) -> Result<()> {
    let state = private(state)?;
    fs::remove_file(credential(&state, fs::read_to_string(token)?.trim())?)?;
    fs::File::open(state.join("credentials"))?.sync_all()?;
    Ok(())
}

const PAUSED: &str = "pool.paused";
const DRAINING: &str = "pool.draining";

pub enum PoolAction {
    Drain,
    Pause,
    Resume,
}

fn marked(path: &Path) -> bool {
    // Inaccessible is closed. Only ENOENT means the operator fence is absent.
    !matches!(fs::symlink_metadata(path), Err(e) if e.kind() == std::io::ErrorKind::NotFound)
}

pub fn pool_paused(state: &Path) -> bool {
    marked(&state.join(PAUSED))
}

pub fn pool_draining(state: &Path) -> bool {
    marked(&state.join(DRAINING))
}

fn operator_lock(state: &Path) -> Result<fs::File> {
    let lock = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(state.join("pool.lock"))?;
    lock.lock()?;
    Ok(lock)
}

fn reserve_marker(state: &Path, marker: &str) -> Result<()> {
    let path = state.join(format!("{marker}.reserve"));
    if !marked(&path) {
        new_private(&path, b"")?;
    }
    let meta = path.symlink_metadata()?;
    ensure!(
        meta.is_file()
            && meta.nlink() == 1
            && meta.uid() == Uid::effective().as_raw()
            && meta.mode() & 0o077 == 0
            && meta.len() == 0,
        "invalid pool marker reserve"
    );
    Ok(())
}

/// Reserve both inodes and the operator lock before admitting pooled work.
/// Restarting a paused service must not lift its fence or need spare inodes.
pub fn prepare_pool_controls(state: &Path) -> Result<()> {
    let _lock = operator_lock(state)?;
    if !pool_paused(state) {
        reserve_marker(state, PAUSED)?;
        if !pool_draining(state) {
            reserve_marker(state, DRAINING)?;
        }
        fs::File::open(state)?.sync_all()?;
    }
    Ok(())
}

fn close_pool(state: &Path, marker: &str) -> Result<()> {
    let spare = state.join(format!("{marker}.reserve"));
    let path = state.join(marker);
    if marked(&spare) {
        // Same directory, no new file inode. Metadata errors still propagate.
        fs::rename(spare, path)?;
    } else {
        // Also support an offline operator before the first daemon start.
        new_private(&path, b"")?;
    }
    Ok(())
}

fn resume(state: &Path) -> Result<()> {
    let db = rusqlite::Connection::open_with_flags(
        state.join("ledger.sqlite"),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE,
    )?;
    db.busy_timeout(std::time::Duration::from_secs(5))?;
    db.execute_batch("PRAGMA synchronous=FULL; PRAGMA trusted_schema=OFF; BEGIN IMMEDIATE;")?;
    let gate = crate::store::pool_gate(&db)?;
    if !gate.blocked && !pool_paused(state) && !pool_draining(state) {
        return Ok(());
    }
    let busy: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM slots WHERE pooled=1)",
        [],
        |r| r.get(0),
    )?;
    ensure!(
        !busy,
        "global reservations still present, wait for confirmed teardown"
    );
    reserve_marker(state, PAUSED)?;
    reserve_marker(state, DRAINING)?;
    fs::File::open(state)?.sync_all()?;
    // Rotate the admission epoch durably BEFORE lifting any fence. Even a
    // pending request that missed both marker changes must not bind later.
    // On failure the marker remains authoritative. Another resume is safe.
    crate::store::audit(
        &db,
        "pool_resume_fence",
        serde_json::json!({
            "reset_fault_seq":gate.blocked.then_some(gate.seq)
        }),
    )?;
    db.execute_batch("COMMIT")?;
    for marker in [DRAINING, PAUSED] {
        let path = state.join(marker);
        if marked(&path) {
            fs::remove_file(path)?;
        }
    }
    Ok(())
}

pub fn change_pool(state: &Path, action: PoolAction) -> Result<()> {
    let (paused, draining) = update_pool(state, action)?;
    println!("pool_paused={paused} pool_draining={draining}");
    Ok(())
}

pub fn update_pool(state: &Path, action: PoolAction) -> Result<(bool, bool)> {
    let state = private(state)?;
    // Closing must work offline and even with a read-only ledger. Only a
    // resume needs SQLite. This lock serializes all operator commands.
    let _lock = operator_lock(&state)?;
    match action {
        PoolAction::Pause if !pool_paused(&state) => close_pool(&state, PAUSED)?,
        PoolAction::Drain if !pool_paused(&state) && !pool_draining(&state) => {
            close_pool(&state, DRAINING)?
        }
        PoolAction::Resume
            if pool_paused(&state)
                || pool_draining(&state)
                || state.join("ledger.sqlite").try_exists()? =>
        {
            resume(&state)?
        }
        _ => (),
    }
    fs::File::open(&state)?.sync_all()?;
    Ok((pool_paused(&state), pool_draining(&state)))
}

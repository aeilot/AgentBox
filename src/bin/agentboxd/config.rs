//! Operator configuration and credentials. No tenant supplies a host path.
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
        /// Allow this credential to request experimental cross-group pooling.
        #[arg(long)]
        global: bool,
    },
    /// Remove a credential. Existing invocations are still bounded by their lease.
    Revoke {
        #[arg(long)]
        state_dir: PathBuf,
        #[arg(long)]
        token_file: PathBuf,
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
    #[arg(long, default_value_t = 3, value_parser=clap::value_parser!(u32).range(1..=256))]
    max_slots: u32,
    /// Total budget for the slot leaves, excluding the daemon and system reserve.
    #[arg(long,default_value_t=2304,value_parser=clap::value_parser!(u64).range(640..=1_048_576))]
    host_memory_mib: u64,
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
    pub image: Image,
    pub policy: String,
    pub pool: bool,
    pub slots: usize,
    pub slot_mib: u64,
    pub idle_s: u32,
    pub cgroup: Option<PathBuf>,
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
            Accel::Tcg if self.dev => "tcg",
            _ => bail!("unsupported accelerator or missing explicit --dev"),
        };
        let cgroup = self.cgroup_root.map(|p| p.canonicalize()).transpose()?;
        if !self.dev {
            #[cfg(target_os = "linux")]
            crate::linux::check()?;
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
        let digest = vm::image_id(&dir)?;
        ensure!(
            self.image_digest.as_ref().is_none_or(|v| v == &digest),
            "guest digest mismatch"
        );
        let qemu = binary(self.qemu, &format!("qemu-system-{arch}"))?;
        let qemu_img = if self.allow_snapshot_reuse {
            binary(self.qemu_img, "qemu-img")?
        } else {
            PathBuf::new()
        };
        let image = Image {
            arch,
            dir,
            digest,
            qemu,
            qemu_img,
            accel: accel.into(),
            hardened: !self.dev,
        };
        let capacity = (self.host_memory_mib / self.slot_memory_mib).min(self.max_slots as u64);
        ensure!(capacity > 0, "host budget smaller than one VM");
        let hashes = (
            vm::checksum(&image.qemu)?,
            if self.allow_snapshot_reuse {
                vm::checksum(&image.qemu_img)?
            } else {
                String::new()
            },
            vm::checksum(&env::current_exe()?)?,
        );
        let policy = hex::encode(Sha256::digest(serde_json::to_vec(&(
            &image,
            hashes,
            self.slot_memory_mib,
            &cgroup,
            self.allow_snapshot_reuse,
            self.idle_s,
        ))?));
        Ok(Config {
            state,
            socket,
            image,
            policy,
            pool: self.allow_snapshot_reuse,
            slots: capacity as usize,
            slot_mib: self.slot_memory_mib,
            idle_s: self.idle_s,
            cgroup,
        })
    }
}

#[derive(serde::Serialize, serde::Deserialize)]
pub struct Identity {
    pub principal: String,
    pub global: bool,
}

fn credential(state: &Path, token: &str) -> Result<PathBuf> {
    ensure!(
        token.len() == 64 && token.bytes().all(|c| c.is_ascii_hexdigit()),
        Error::denied()
    );
    Ok(state
        .join("credentials")
        .join(hex::encode(Sha256::digest(token.as_bytes()))))
}

pub fn authenticate(state: &Path, token: &str) -> Result<Identity> {
    let path = credential(state, token)?;
    let bytes = fs::read(path).map_err(|_| Error::denied())?;
    Ok(serde_json::from_slice(&bytes).map_err(|_| Error::denied())?)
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
    let state = private(state)?;
    private(&state.join("credentials"))?;
    let token = format!("{}{}", id(), id());
    new_private(out, format!("{token}\n").as_bytes())?;
    new_private(
        &credential(&state, &token)?,
        &serde_json::to_vec(&identity)?,
    )?;
    Ok(())
}
pub fn revoke(state: &Path, token: &Path) -> Result<()> {
    let state = private(state)?;
    fs::remove_file(credential(&state, fs::read_to_string(token)?.trim())?)?;
    Ok(())
}

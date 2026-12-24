//! Single-purpose PID 1 for the Apple offline image. All mount points,
//! sources and capabilities are fixed before there is an execution epoch.
use crate::channel::Channel;
use agentbox_apple_init::{Handshake, PROTOCOL, id};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use nix::{
    mount::{MsFlags as M, mount},
    sys::stat::Mode,
    unistd::{Gid, Uid, chown},
};
use serde_json::json;
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    os::{
        fd::AsRawFd,
        unix::fs::{FileTypeExt, MetadataExt, PermissionsExt},
    },
    path::Path,
};

fn attach(source: &str, target: &str, kind: &str, flags: M, options: Option<&str>) -> Result<()> {
    mount(Some(source), target, Some(kind), flags, options)?;
    Ok(())
}

fn port() -> Result<()> {
    let mut found = false;
    for item in fs::read_dir("/sys/class/virtio-ports")? {
        let path = item?.path();
        let name = path
            .file_name()
            .and_then(|n| n.to_str())
            .context("port name")?;
        if !name
            .strip_prefix("vport")
            .and_then(|v| v.strip_suffix("p1"))
            .is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
        {
            continue;
        }
        if fs::read(path.join("name"))? != b"agentbox\n" {
            continue;
        }
        let device = format!("/dev/{name}");
        let m = fs::symlink_metadata(&device)?;
        ensure!(
            !found && m.file_type().is_char_device() && m.uid() == 0,
            "unexpected control device"
        );
        fs::set_permissions(&device, fs::Permissions::from_mode(0o600))?;
        if device != "/dev/vport0p1" {
            std::os::unix::fs::symlink(device, "/dev/vport0p1")?;
        }
        found = true;
    }
    ensure!(found, "control device not found");
    Ok(())
}

pub fn setup() -> Result<bool> {
    ensure!(
        std::process::id() == 1 && Uid::effective().is_root(),
        "require guest PID 1"
    );
    nix::sys::prctl::set_no_new_privs()?;
    nix::sys::prctl::set_dumpable(false)?;
    nix::sys::stat::umask(Mode::from_bits_truncate(0o022));
    let dev = M::MS_NOSUID | M::MS_NOEXEC;
    let locked = dev | M::MS_NODEV;
    attach("devtmpfs", "/dev", "devtmpfs", dev, None)?;
    fs::create_dir_all("/dev/pts")?;
    attach("devpts", "/dev/pts", "devpts", dev, Some("mode=0620"))?;
    fs::create_dir("/run/jobs")?;
    attach("cgroup2", "/run/jobs", "cgroup2", locked, None)?;
    for name in ["foreground", "service"] {
        let dir = Path::new("/run/jobs").join(name);
        fs::create_dir(&dir)?;
        OpenOptions::new()
            .write(true)
            .open(dir.join("cgroup.kill"))?;
    }
    attach("proc", "/proc", "proc", locked, Some("hidepid=2"))?;
    attach("sysfs", "/sys", "sysfs", locked | M::MS_RDONLY, None)?;
    port()?;
    let data = M::MS_NOSUID | M::MS_NODEV;
    attach("tmpfs", "/tmp", "tmpfs", data, Some("size=48m,mode=1777"))?;
    attach(
        "tmpfs",
        "/workspace",
        "tmpfs",
        data,
        Some("size=128m,mode=0700"),
    )?;
    chown(
        "/workspace",
        Some(Uid::from_raw(65534)),
        Some(Gid::from_raw(65534)),
    )?;
    let layer = Path::new("/runtime").try_exists()?;
    if layer {
        ensure!(
            fs::symlink_metadata("/dev/vda")?
                .file_type()
                .is_block_device()
                && fs::read("/sys/block/vda/ro")? == b"1\n",
            "expected read-only runtime"
        );
        fs::set_permissions("/dev/vda", fs::Permissions::from_mode(0o600))?;
        attach(
            "/dev/vda",
            "/runtime",
            "squashfs",
            data | M::MS_RDONLY,
            None,
        )?;
        let table = fs::read_to_string("/proc/mounts")?;
        let mut matches = table
            .lines()
            .filter(|line| line.split_whitespace().nth(1) == Some("/runtime"));
        let mut fields = matches
            .next()
            .context("runtime is not mounted")?
            .split_whitespace();
        ensure!(
            matches.next().is_none()
                && fields.next() == Some("/dev/vda")
                && fields.nth(1) == Some("squashfs"),
            "unexpected runtime mount"
        );
        let flags = fields.next().context("missing runtime options")?;
        ensure!(
            ["ro", "nodev", "nosuid"]
                .iter()
                .all(|required| flags.split(',').any(|f| f == *required)),
            "unsafe runtime options"
        );
    } else {
        ensure!(
            !Path::new("/dev/vda").try_exists()?,
            "unexpected block device"
        );
    }
    Ok(layer)
}

fn refresh(seed: &str, seeded_boot: bool) -> Result<(String, String)> {
    let mut seed = STANDARD.decode(seed)?;
    ensure!(seed.len() == 64, "wrong seed length");
    let mut rng = OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/urandom")?;
    if seeded_boot {
        // The earlier bootloader contribution must never mask a missing
        // entropy device. Mix its output before the independent lease seed.
        let mut hardware = [0; 64];
        File::open("/dev/hwrng")?.read_exact(&mut hardware)?;
        ensure!(
            hardware.iter().any(|v| *v != hardware[0]),
            "invalid hwrng output"
        );
        rng.write_all(&hardware)?;
        hardware.fill(0);
    }
    ensure!(rng.write(&seed)? == 64, "short seed write");
    seed.fill(0);
    // SAFETY: RNDRESEEDCRNG is Linux _IO('R', 7), with no pointer argument.
    ensure!(
        unsafe { libc::ioctl(rng.as_raw_fd(), 0x5207) } == 0,
        "reseed failed"
    );
    let mut bytes = [0; 16];
    rng.read_exact(&mut bytes)?;
    bytes[6] = (bytes[6] & 15) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    let machine = hex::encode(bytes);
    let value = format!(
        "{}-{}-{}-{}-{}\n",
        &machine[..8],
        &machine[8..12],
        &machine[12..16],
        &machine[16..20],
        &machine[20..]
    );
    let source = "/run/boot_id";
    let target = "/proc/sys/kernel/random/boot_id";
    File::create_new(source)?.write_all(value.as_bytes())?;
    mount(Some(source), target, None::<&str>, M::MS_BIND, None::<&str>)?;
    File::create_new("/etc/machine-id")?.write_all(format!("{machine}\n").as_bytes())?;
    fs::write(
        "/proc/sys/kernel/hostname",
        format!("guest-{}", &machine[..12]),
    )?;
    ensure!(
        fs::read_to_string(target)? == value,
        "boot identity mismatch"
    );
    let mut sample = [0; 32];
    rng.read_exact(&mut sample)?;
    Ok((machine, STANDARD.encode(sample)))
}

pub fn authorize(channel: &mut Channel, layer: bool) -> Result<String> {
    let seeded_boot = fs::read_to_string("/proc/sys/kernel/osrelease")?
        .trim_end()
        .ends_with("-agentbox-vzseed1");
    let mut ready =
        json!({"event":"ready","version":PROTOCOL,"runtime_layer":layer,"reconnect":true});
    if seeded_boot {
        ensure!(
            layer
                && fs::read_to_string("/sys/class/misc/hw_random/rng_current")?.trim_end()
                    == "virtio_rng.0",
            "missing VZ entropy device"
        );
        ready["vz_boot_seed"] = 1.into();
    }
    channel.send(ready)?;
    let mut prepared = false;
    let mut restored = false;
    let mut probe = None;
    loop {
        let Some(frame) = channel.handshake()? else {
            // VZ detaches and replaces the pre-tenant port during restore.
            ensure!(
                prepared && !restored && probe.is_none(),
                "unexpected disconnect"
            );
            channel.reconnect()?;
            restored = true;
            channel.send(json!({"event":"ready","version":PROTOCOL,"restored":true}))?;
            continue;
        };
        match serde_json::from_slice(&frame)? {
            Handshake::Prepare { version } if !prepared && version == PROTOCOL => {
                prepared = true;
                channel.send(json!({"event":"prepared","version":PROTOCOL}))?;
            }
            Handshake::Probe { nonce } if prepared && id(&nonce) && probe.is_none() => {
                channel.send(json!({"event":"online","nonce":nonce}))?;
                probe = Some(nonce);
            }
            Handshake::Verify {
                nonce,
                challenge,
                seed,
            } if probe.as_ref() == Some(&nonce) && id(&challenge) => {
                let (identity, sample) = refresh(&seed, seeded_boot)?;
                ensure!(
                    fs::read_dir("/workspace")?.next().is_none()
                        && fs::read_dir("/tmp")?.next().is_none(),
                    "dirty guest"
                );
                channel.send(
                    json!({"event":"verified","nonce":nonce,"challenge":challenge,
                    "sample":sample,"identity":identity,"fresh":true,"clean":true}),
                )?;
                return Ok(challenge);
            }
            _ => bail!("out-of-order admission"),
        }
    }
}

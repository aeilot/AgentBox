//! Versioned GuardedHVF client. No host sandbox or QEMU flags live here.
use super::*;

const LIFETIME: &str = "guarded.lock";

#[cfg(target_os = "macos")]
pub(super) fn check_peer(channel: &UnixStream, pid: u32) -> Result<()> {
    use nix::sys::socket::{getsockopt, sockopt::LocalPeerPid};
    let peer = getsockopt(channel, LocalPeerPid)?;
    ensure!(
        peer > 1 && peer as u32 == pid,
        "unexpected GuardedHVF channel owner"
    );
    Ok(())
}

#[cfg(not(target_os = "macos"))]
pub(super) fn check_peer(_: &UnixStream, _: u32) -> Result<()> {
    bail!("GuardedHVF requires macOS")
}

// The VMM has no interactive input. Its read-only stdin keeps this lock
// alive across exec even if the shim dies before publishing the child PID.
pub(super) fn lifetime(dir: &Path) -> Result<Stdio> {
    let path = dir.join(LIFETIME);
    File::create_new(&path)?;
    let input = File::open(path)?;
    input.try_lock()?;
    Ok(input.into())
}

pub fn guarded_child_present(dir: &Path) -> Result<bool> {
    let lock = match File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(dir.join(LIFETIME))
    {
        Ok(file) => file,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(err) => return Err(err.into()),
    };
    let meta = lock.metadata()?;
    ensure!(
        meta.is_file() && meta.nlink() == 1,
        "invalid VMM lifetime lock"
    );
    match lock.try_lock() {
        Ok(()) => Ok(false),
        Err(std::fs::TryLockError::WouldBlock) => Ok(true),
        Err(err) => Err(err.into()),
    }
}

/// Once the pre-tenant state node has been detached there must be no block
/// nodes, except the exact read-only file explicitly pinned by the operator.
pub(super) fn verify_nodes(nodes: &Value, layer_size: Option<u64>) -> Result<()> {
    let nodes = nodes.as_array().context("invalid QMP block inventory")?;
    let valid = match (nodes.as_slice(), layer_size) {
        ([], None) => true,
        ([node], Some(size)) => {
            node["node-name"] == "runtime"
                && node["drv"] == "file"
                && node["file"] == "../runtime.sqfs"
                && node["image"]["virtual-size"] == size
                && node["ro"] == true
                && node["active"] == true
                && node["backing_file_depth"] == 0
                && node["children"] == json!([])
        }
        _ => false,
    };
    ensure!(valid, "unexpected live block device");
    Ok(())
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Backend {
    executable: PathBuf,
    pub managed: bool,
    pub sha256: String,
    pub report: Report,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Report {
    protocol: u32,
    version: String,
    pub policy_sha256: String,
    qemu_sha256: String,
    runtime_sha256: String,
    libraries: usize,
    confinement: String,
    probes_passed: bool,
}

fn digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn check_binary(path: &Path, sha256: &str) -> Result<()> {
    let uid = nix::unistd::Uid::effective().as_raw();
    for parent in path.ancestors().skip(1) {
        let m = parent.symlink_metadata()?;
        let tmp = (parent == Path::new("/private/tmp") || parent == Path::new("/tmp"))
            && m.uid() == 0
            && m.mode() & 0o1000 != 0;
        ensure!(
            m.is_dir() && (m.uid() == uid || m.uid() == 0) && (tmp || m.mode() & 0o022 == 0),
            "untrusted GuardedHVF installation directory"
        );
    }
    let meta = path.symlink_metadata()?;
    ensure!(
        meta.is_file()
            && meta.nlink() == 1
            && (meta.uid() == 0 || meta.uid() == uid)
            && meta.mode() & 0o6022 == 0
            && meta.mode() & 0o111 != 0
            && (1..=64 << 20).contains(&meta.len())
            && digest(sha256)
            && checksum(path)? == sha256,
        "invalid GuardedHVF binary or digest"
    );
    Ok(())
}

impl Report {
    fn validate(&self, qemu: &str, runtime: &str, policy: &str) -> Result<()> {
        ensure!(
            self.protocol == 1
                && self.confinement == "seatbelt-v1"
                && self.probes_passed
                && !self.version.is_empty()
                && self.version.len() <= 64
                && self
                    .version
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b".+-".contains(&b))
                && self.libraries <= 96
                && digest(&self.policy_sha256)
                && self.policy_sha256 == policy
                && digest(qemu)
                && self.qemu_sha256 == qemu
                && digest(runtime)
                && self.runtime_sha256 == runtime,
            "GuardedHVF protocol, probe or runtime mismatch"
        );
        Ok(())
    }

    fn receipt(&self, pid: u32) -> String {
        format!(
            "guarded-hvf/1 {pid} {} {}\n",
            self.policy_sha256, self.runtime_sha256
        )
    }
}

impl Backend {
    pub fn admit(
        executable: PathBuf,
        sha256: String,
        qemu: &Path,
        qemu_hash: &str,
        runtime: &str,
        policy: &str,
        managed: bool,
    ) -> Result<Self> {
        ensure!(
            cfg!(all(target_os = "macos", target_arch = "aarch64")),
            "GuardedHVF requires Apple Silicon"
        );
        check_binary(&executable, &sha256)?;
        // This check runs before a daemon accepts requests. Bound the control
        // response and the entire probe, including a deadlocked child.
        let mut child = std::process::Command::new(&executable)
            .env_clear()
            .arg("check-v1")
            .arg(qemu)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .spawn()?;
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        loop {
            if let Some(status) = child.try_wait()? {
                ensure!(status.success(), "GuardedHVF admission failed");
                break;
            }
            if std::time::Instant::now() >= deadline {
                let _ = child.kill();
                child.wait()?;
                bail!("GuardedHVF admission timed out");
            }
            std::thread::sleep(Duration::from_millis(2));
        }
        let mut response = Vec::new();
        let pipe = child.stdout.take().context("missing admission pipe")?;
        // A descendant retaining the pipe must never make a successful
        // child exit turn into an unbounded blocking read.
        use std::os::fd::AsRawFd;
        // SAFETY: pipe is live and exclusively read here after child exit.
        ensure!(
            unsafe { libc::fcntl(pipe.as_raw_fd(), libc::F_SETFL, libc::O_NONBLOCK) } == 0,
            "cannot bound the admission pipe"
        );
        pipe.take(4097).read_to_end(&mut response)?;
        ensure!(response.len() <= 4096, "oversized admission report");
        let report: Report = serde_json::from_slice(&response)?;
        report.validate(qemu_hash, runtime, policy)?;
        check_binary(&executable, &sha256)?;
        Ok(Self {
            executable,
            managed,
            sha256,
            report,
        })
    }
}

pub(super) async fn launch(
    image: &Image,
    reusable: bool,
    template: Option<&str>,
    trace: bool,
) -> Result<Child> {
    use tokio::io::AsyncReadExt;
    ensure!(
        image.arch == "aarch64"
            && image.network.is_none()
            && image.tools.is_none()
            && !image.hardened
            && image.accel == "hvf-guarded"
            && (reusable || template.is_none())
            && image.qemu_img.as_os_str().is_empty()
            && image.qemu_img_sha256.is_none(),
        "GuardedHVF requires the offline primary image"
    );
    let backend = image.guarded.as_ref().context("missing GuardedHVF pin")?;
    ensure!(
        !backend.managed || (!reusable && template.is_none()),
        "managed HVF forbids rollback and template restore"
    );
    let files = image.apple_files.as_ref().context("missing boot seals")?;
    let mode = match (reusable, template) {
        (true, Some(_)) => "restore",
        (true, None) => "capture",
        _ => "fresh",
    };
    let request = json!({
        "trace":trace,"mode":mode, "state_sha256":template, "qemu":image.qemu,
        "qemu_sha256":image.qemu_sha256, "policy_sha256":backend.report.policy_sha256,
        "runtime_sha256":backend.report.runtime_sha256, "guest":image.dir,
        "kernel_sha256":files.kernel.digest, "initrd_sha256":files.ramdisk.digest,
        "layer_sha256":files.layer.as_ref().map(|s|&s.digest),
        "vcpus":image.vcpus, "memory_mib":image.guest_memory_mib
    });
    check_binary(&backend.executable, &backend.sha256)?;
    let mut child = Command::new(&backend.executable)
        .env_clear()
        .current_dir("vmm")
        .arg("launch-v1")
        .arg(request.to_string())
        .stdin(lifetime(Path::new("."))?)
        .stdout(Stdio::piped())
        .kill_on_drop(true)
        .spawn()?;
    let pid = child.id().context("missing backend PID")?;
    // The lock covers the interval before PID publication. A receipt cannot
    // substitute for the parked-state, live socket and inventory checks.
    let mut ack = Vec::new();
    let pipe = child.stdout.take().context("missing launch pipe")?;
    let admission = timeout(
        Duration::from_secs(10),
        pipe.take(257).read_to_end(&mut ack),
    )
    .await;
    if !matches!(admission, Ok(Ok(_))) || ack != backend.report.receipt(pid).as_bytes() {
        let _ = child.kill().await;
        bail!("GuardedHVF launch was not admitted");
    }
    fs::write("vmm/launch.pid", pid.to_string())?;
    fs::rename("vmm/launch.pid", "vmm/vmm.pid")?;
    Ok(child)
}
#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(target_os = "macos")]
    #[tokio::test]
    async fn both_ends_are_bound_to_the_expected_process() -> Result<()> {
        let dir = tempfile::tempdir_in("/private/tmp")?;
        let path = dir.path().join("peer.sock");
        let listener = tokio::net::UnixListener::bind(&path)?;
        let client = UnixStream::connect(path).await?;
        let (server, _) = listener.accept().await?;
        // LOCAL_PEERPID is only defined while the other end is connected.
        for socket in [&client, &server] {
            check_peer(socket, std::process::id())?;
            assert!(check_peer(socket, std::process::id() + 1).is_err());
        }
        Ok(())
    }

    #[test]
    fn lifetime_evidence_precedes_pid_publication() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let slot = dir.path();
        assert!(!guarded_child_present(slot)?);
        let stdin = lifetime(slot)?;
        assert!(guarded_child_present(slot)?);
        assert!(lifetime(slot).is_err());
        drop(stdin);
        // A concurrent fork in another test holds the descriptor until exec.
        // As in the reaper, require observed unlock before freeing the slot.
        let end = std::time::Instant::now() + Duration::from_secs(1);
        while guarded_child_present(slot)? {
            ensure!(std::time::Instant::now() < end, "lifetime lock leaked");
            std::thread::sleep(Duration::from_millis(2));
        }
        assert!(!guarded_child_present(slot)?);
        fs::hard_link(slot.join(LIFETIME), slot.join("alias"))?;
        assert!(guarded_child_present(slot).is_err());
        Ok(())
    }

    #[test]
    fn qmp_inventory_matches_only_the_selected_read_only_device() {
        let layer = json!({
            "node-name":"runtime","drv":"file","file":"../runtime.sqfs",
            "ro":true,"active":true,"backing_file_depth":0,"children":[],
            "image":{"virtual-size":4096}
        });
        assert!(verify_nodes(&json!([]), None).is_ok());
        assert!(verify_nodes(&json!([layer]), Some(4096)).is_ok());
        for nodes in [json!([layer]), json!([{"node-name":"state"}]), json!(null)] {
            assert!(verify_nodes(&nodes, None).is_err());
        }
        for nodes in [
            json!([]),
            json!([layer, layer]),
            json!([layer,{"node-name":"state"}]),
        ] {
            assert!(verify_nodes(&nodes, Some(4096)).is_err());
        }
        for (key, wrong) in [
            ("node-name", json!("state")),
            ("drv", json!("qcow2")),
            ("file", json!("../other")),
            ("ro", json!(false)),
            ("active", json!(false)),
            ("backing_file_depth", json!(1)),
            ("children", json!([{}])),
            ("image", json!({"virtual-size":8192})),
        ] {
            let mut changed = layer.clone();
            changed[key] = wrong;
            assert!(
                verify_nodes(&json!([changed]), Some(4096)).is_err(),
                "{key}"
            );
        }
    }

    #[test]
    fn strict_admission_binds_runtime_and_policy() -> Result<()> {
        let qemu = "a".repeat(64);
        let runtime = "b".repeat(64);
        let policy = "c".repeat(64);
        let v = json!({"protocol":1,"version":"0.1.0","confinement":"seatbelt-v1",
          "probes_passed":true,"runtime_sha256":runtime, "qemu_sha256":qemu,
          "policy_sha256":policy,"libraries":28});
        let decode = |v| -> Result<Report> {
            let report: Report = serde_json::from_value(v)?;
            report.validate(&qemu, &runtime, &policy)?;
            Ok(report)
        };
        let good = decode(v.clone())?;
        assert_eq!(
            good.receipt(123),
            format!("guarded-hvf/1 123 {policy} {runtime}\n")
        );
        for (key, wrong) in [
            ("protocol", json!(2)),
            ("probes_passed", json!(false)),
            ("runtime_sha256", json!(qemu)),
            ("qemu_sha256", json!(runtime)),
            ("policy_sha256", json!("wrong")),
            ("policy_sha256", json!(runtime)),
            ("confinement", json!("unconfined")),
            ("version", json!("")),
            ("unknown", json!(true)),
        ] {
            let mut invalid = v.clone();
            invalid[key] = wrong;
            assert!(decode(invalid).is_err(), "{key}");
        }
        Ok(())
    }

    #[test]
    fn backend_cannot_change_after_admission() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().canonicalize()?.join("backend");
        fs::write(&path, b"first")?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700))?;
        let hash = checksum(&path)?;
        check_binary(&path, &hash)?;
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o777))?;
        assert!(check_binary(&path, &hash).is_err());
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700))?;
        fs::write(&path, b"other")?;
        assert!(check_binary(&path, &hash).is_err());
        Ok(())
    }
}

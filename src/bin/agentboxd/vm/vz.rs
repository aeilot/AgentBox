//! Native VZ boot record transport. The reusable image never contains a seed.
use super::*;
use std::os::fd::AsRawFd;

pub(super) const BOOT_COPY: &str = "vmm/boot.initrd";
pub(super) const RAMDISK: &str = "initrd.lz4";
const BOOT_FD: libc::c_int = 3;

// Check the framing on the same bytes that are pinned. Mixing a legacy
// loader and a seeded image can stall before Linux brings up its console.
pub(super) fn check_format(prefix: &[u8], seeded: bool) -> Result<()> {
    let legacy_lz4 = prefix.starts_with(&[0x02, 0x21, 0x4c, 0x18]);
    ensure!(
        legacy_lz4 == seeded,
        "VZ boot mode and ramdisk format disagree"
    );
    Ok(())
}

pub(super) fn private_ramdisk(source: &Path) -> Result<File> {
    let path = Path::new(BOOT_COPY);
    stage_copy(source, path)?;
    let fd = unlink_private(path)?;
    advise_read(&fd)?;
    Ok(fd)
}

// A new APFS clone has its own cold file cache. Issue a bounded read hint
// before the interleaved seal readers run. Every byte is still read back
// and authenticated, including if the kernel discards or rejects the hint.
pub(super) fn advise_read(file: &File) -> Result<()> {
    #[cfg(target_os = "macos")]
    {
        let hint = libc::radvisory {
            ra_offset: 0,
            ra_count: file.metadata()?.len().min(16 << 20) as libc::c_int,
        };
        // SAFETY: the file and the kernel's read-only input live through fcntl.
        unsafe { libc::fcntl(file.as_raw_fd(), libc::F_RDADVISE, &hint) };
    }
    #[cfg(not(target_os = "macos"))]
    let _ = file;
    Ok(())
}

fn unlink_private(path: &Path) -> Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let meta = file.metadata()?;
    ensure!(meta.is_file() && meta.nlink() == 1, "invalid VZ boot copy");
    fs::remove_file(path)?;
    ensure!(file.metadata()?.nlink() == 0, "VZ boot copy still linked");
    file.set_permissions(fs::Permissions::from_mode(0o600))?;
    Ok(file)
}

// stdin and stdout already carry independent data and control sockets.
// The worker may touch fd 3 only after the shim sends the approval byte.
pub(super) fn inherit_ramdisk(worker: &mut Command, file: &File) -> Result<()> {
    let owned = file.try_clone()?;
    // SAFETY: Command retains the open descriptor through spawn. The child
    // only invokes async-signal-safe fd operations between fork and exec.
    unsafe {
        worker.pre_exec(move || {
            let from = owned.as_raw_fd();
            let rc = if from == BOOT_FD {
                libc::fcntl(from, libc::F_SETFD, 0)
            } else {
                libc::dup2(from, BOOT_FD)
            };
            if rc < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{FileExt, symlink};

    #[test]
    fn verify_the_anonymous_copy_before_any_append() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let original = dir.path().join("original");
        let copy = dir.path().join("copy");
        fs::write(&original, b"pinned bytes")?;
        let pin = Seal::pin(&original)?;
        let verify = |fd: &File| seal::verify_with_ramdisk(&[], Some((fd, &pin)));
        assert!(verify(&File::open(&original)?).is_err());
        stage_copy(&original, &copy)?;
        let fd = unlink_private(&copy)?;
        assert!(!copy.try_exists()?);
        verify(&fd)?;
        fd.write_all_at(b"X", 5)?;
        assert!(verify(&fd).is_err());
        assert_eq!(fs::read(&original)?, b"pinned bytes");
        Ok(())
    }

    #[test]
    fn reject_linked_or_substituted_boot_copies() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let original = dir.path().join("original");
        fs::write(&original, b"copy")?;
        let link = dir.path().join("link");
        symlink(&original, &link)?;
        assert!(unlink_private(&link).is_err());
        fs::hard_link(&original, dir.path().join("alias"))?;
        assert!(unlink_private(&original).is_err());
        assert_eq!(fs::read(&original)?, b"copy");
        Ok(())
    }

    #[test]
    fn mismatched_boot_modes_never_reach_the_worker() {
        let gzip = b"\x1f\x8b\x08\0";
        let lz4 = b"\x02\x21\x4c\x18";
        assert!(check_format(gzip, true).is_err());
        assert!(check_format(lz4, false).is_err());
        assert!(check_format(gzip, false).is_ok());
        assert!(check_format(lz4, true).is_ok());
    }
}

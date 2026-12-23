//! Additional confinement for the Linux shim and its VMM. Apply Landlock on
//! the single shim thread, before it creates any children or background tasks.
use crate::vm::Image;
use anyhow::{Context, Result, ensure};
use landlock::{
    ABI, Access, AccessFs, CompatLevel, Compatible, PathBeneath, PathFd, Ruleset, RulesetAttr,
    RulesetCreatedAttr, RulesetStatus,
};
use seccompiler::{
    BpfProgram, SeccompAction, SeccompCmpArgLen, SeccompCmpOp, SeccompCondition, SeccompFilter,
    SeccompRule,
};
use std::{collections::BTreeMap, path::Path};

const ABI_REQUIRED: ABI = ABI::V3;

fn required_ruleset() -> Result<landlock::RulesetCreated> {
    Ruleset::default()
        .set_compatibility(CompatLevel::HardRequirement)
        .handle_access(AccessFs::from_all(ABI_REQUIRED))?
        .create()
        .context("Landlock ABI 3 or later is required")
}
pub fn check() -> Result<()> {
    required_ruleset()?;
    vmm_filter()?;
    Ok(())
}

pub fn confine(image: &Image) -> Result<()> {
    use AccessFs::*;
    let mut rules = required_ruleset()?;
    rules = rules.add_rule(PathBeneath::new(
        PathFd::new(".")?,
        ReadFile | WriteFile | ReadDir | MakeReg | RemoveFile | MakeSock | Truncate,
    ))?;
    for path in [&image.qemu, &image.qemu_img] {
        if !path.as_os_str().is_empty() {
            rules = rules.add_rule(PathBeneath::new(PathFd::new(path)?, ReadFile | Execute))?;
        }
    }
    for path in [image.dir.join("kernel"), image.dir.join("initrd.gz")] {
        rules = rules.add_rule(PathBeneath::new(PathFd::new(path)?, ReadFile))?;
    }
    // Only the dynamic loader, shared libraries and firmware search paths.
    for name in [
        "/lib",
        "/lib64",
        "/usr/lib",
        "/usr/lib64",
        "/usr/share/qemu",
        "/usr/share/seabios",
        "/usr/share/qemu-system-x86",
    ] {
        if Path::new(name).is_dir() {
            rules = rules.add_rule(PathBeneath::new(
                PathFd::new(name)?,
                ReadDir | ReadFile | Execute,
            ))?;
        }
    }
    for name in [
        "/etc/ld.so.cache",
        "/etc/localtime",
        "/dev/random",
        "/dev/urandom",
        "/dev/zero",
    ] {
        if Path::new(name).exists() {
            rules = rules.add_rule(PathBeneath::new(PathFd::new(name)?, ReadFile))?;
        }
    }
    for name in ["/dev/kvm", "/dev/null"] {
        rules = rules.add_rule(PathBeneath::new(PathFd::new(name)?, ReadFile | WriteFile))?;
    }
    let status = rules.restrict_self()?;
    ensure!(
        status.no_new_privs && status.ruleset == RulesetStatus::FullyEnforced,
        "incomplete filesystem confinement"
    );
    Ok(())
}

/// Complement QEMU's built-in sandbox. QEMU only listens on private AF_UNIX
/// sockets. The shim initiates both connections. Also deny indirect process
/// access and io_uring, which this diskless device profile does not require.
pub fn vmm_filter() -> Result<BpfProgram> {
    let mut deny = BTreeMap::new();
    for syscall in [
        libc::SYS_connect,
        libc::SYS_ptrace,
        libc::SYS_process_vm_readv,
        libc::SYS_process_vm_writev,
        libc::SYS_pidfd_getfd,
        libc::SYS_pidfd_send_signal,
        libc::SYS_io_uring_setup,
        libc::SYS_unshare,
        libc::SYS_setns,
        libc::SYS_bpf,
        libc::SYS_userfaultfd,
        libc::SYS_keyctl,
        libc::SYS_add_key,
        libc::SYS_request_key,
    ] {
        deny.insert(syscall, vec![]);
    }
    deny.insert(
        libc::SYS_socket,
        vec![SeccompRule::new(vec![SeccompCondition::new(
            0,
            SeccompCmpArgLen::Dword,
            SeccompCmpOp::Ne,
            libc::AF_UNIX as u64,
        )?])?],
    );
    let filter = SeccompFilter::new(
        deny,
        SeccompAction::Allow,
        SeccompAction::Errno(libc::EPERM as u32),
        std::env::consts::ARCH.try_into()?,
    )?;
    Ok(filter.try_into()?)
}

//! Each leaf is stable across handovers. Only the ledger changes the payer.
use anyhow::{Context, Result, ensure};
use std::{
    fs,
    path::{Path, PathBuf},
};

fn read(dir: &Path, file: &str) -> Result<String> {
    Ok(fs::read_to_string(dir.join(file))
        .with_context(|| format!("reading {file}"))?
        .trim()
        .to_string())
}
fn field(dir: &Path, file: &str, key: &str) -> Result<u64> {
    let value = read(dir, file)?;
    let prefix = format!("{key} ");
    Ok(value
        .lines()
        .find_map(|line| line.strip_prefix(&prefix))
        .with_context(|| format!("{key} missing in {file}"))?
        .parse()?)
}

pub fn check_root(dir: &Path) -> Result<()> {
    #[cfg(target_os = "linux")]
    {
        use nix::sys::statfs::{CGROUP2_SUPER_MAGIC, statfs};
        ensure!(
            statfs(dir)?.filesystem_type() == CGROUP2_SUPER_MAGIC,
            "expected cgroup v2"
        );
    }
    ensure!(
        cfg!(target_os = "linux"),
        "cgroup enforcement requires Linux"
    );
    let enabled = read(dir, "cgroup.subtree_control")?;
    for key in ["cpu", "memory", "pids"] {
        ensure!(
            enabled.split_whitespace().any(|name| name == key),
            "missing {key} delegation"
        );
    }
    ensure!(
        read(dir, "cgroup.procs")?.is_empty(),
        "delegated root must be empty"
    );
    Ok(())
}

#[derive(Clone)]
pub struct Leaf {
    pub dir: PathBuf,
    mib: u64,
    vcpus: u32,
}
impl Leaf {
    pub fn new(root: &Path, slot: &str, mib: u64, vcpus: u32) -> Self {
        Self {
            dir: root.join(format!("abx-{slot}")),
            mib,
            vcpus,
        }
    }
    fn limits(&self) -> [(&'static str, String); 5] {
        [
            ("cpu.max", format!("{} 100000", self.vcpus * 100000)),
            ("memory.max", (self.mib * 1048576).to_string()),
            ("memory.swap.max", "0".into()),
            ("memory.oom.group", "1".into()),
            ("pids.max", "128".into()),
        ]
    }
    pub fn create(&self) -> Result<()> {
        fs::create_dir(&self.dir)?;
        for (file, limit) in self.limits() {
            fs::write(self.dir.join(file), limit).with_context(|| format!("setting {file}"))?;
        }
        self.verify()
    }
    pub fn verify(&self) -> Result<()> {
        for (file, limit) in self.limits() {
            ensure!(read(&self.dir, file)? == limit, "cgroup drift in {file}");
        }
        ensure!(
            self.dir.join("cgroup.kill").exists(),
            "cgroup.kill required"
        );
        Ok(())
    }
    pub fn attach(&self, pid: u32) -> Result<()> {
        fs::write(self.dir.join("cgroup.procs"), pid.to_string())?;
        self.contains(pid)
    }
    pub fn oom_kills(&self) -> Result<u64> {
        field(&self.dir, "memory.events", "oom_kill")
    }
    pub fn contains(&self, pid: u32) -> Result<()> {
        let members = read(&self.dir, "cgroup.procs")?;
        ensure!(
            members.lines().any(|line| line.parse::<u32>() == Ok(pid)),
            "process outside assigned cgroup"
        );
        Ok(())
    }
    pub fn verify_pair(&self, shim: u32, vmm: u32) -> Result<()> {
        let mut members = read(&self.dir, "cgroup.procs")?
            .lines()
            .map(str::parse::<u32>)
            .collect::<Result<Vec<_>, _>>()?;
        // A task may be reported twice while the kernel walks cgroup.procs.
        members.sort_unstable();
        members.dedup();
        ensure!(
            shim != vmm
                && members.len() == 2
                && members.contains(&shim)
                && members.contains(&vmm)
                && field(&self.dir, "cgroup.stat", "nr_descendants")? == 0,
            "unexpected member or descendant in VM cgroup"
        );
        Ok(())
    }
    pub fn cpu(&self) -> Result<u64> {
        field(&self.dir, "cpu.stat", "usage_usec")
    }
    pub fn memory(&self) -> Result<u64> {
        Ok(read(&self.dir, "memory.current")?.parse()?)
    }
    pub fn populated(&self) -> Result<bool> {
        Ok(field(&self.dir, "cgroup.events", "populated")? != 0)
    }
    pub fn kill(&self) -> Result<()> {
        Ok(fs::write(self.dir.join("cgroup.kill"), "1")?)
    }
}

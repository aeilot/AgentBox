//! A small, independent lease watchdog outside the VM memory/CPU leaf.
//! Its only authority is a pre-opened cgroup.kill for this reservation. The
//! watchdog and shim hold opposite ends of a private socket pair. No tenant
//! and no restarted control plane can send a renewal to this descriptor.
use crate::{limits::Leaf, now_ms};
use anyhow::{Context, Result, ensure};
use std::{
    fs::{File, OpenOptions},
    io::Write,
    os::fd::{AsFd, OwnedFd},
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UnixStream,
    process::Command,
    time::{Instant, timeout},
};

fn socket(fd: impl AsFd) -> Result<UnixStream> {
    let stream = std::os::unix::net::UnixStream::from(fd.as_fd().try_clone_to_owned()?);
    stream.set_nonblocking(true)?;
    Ok(UnixStream::from_std(stream)?)
}

/// Start this before the shim is moved into its leaf. No numeric PID or pathname
/// lookup is required to revoke access later.
pub fn start(leaf: &Leaf, state: &Path) -> Result<Stdio> {
    let kill = OpenOptions::new()
        .write(true)
        .open(leaf.dir.join("cgroup.kill"))?;
    let (monitor, worker) = std::os::unix::net::UnixStream::pair()?;
    let mut child = Command::new(std::env::current_exe()?)
        .arg("guard")
        .current_dir(state)
        .env_clear()
        .process_group(0)
        .stdin(Stdio::from(OwnedFd::from(monitor)))
        .stdout(Stdio::from(kill))
        .stderr(Stdio::inherit())
        .spawn()?;
    tokio::spawn(async move {
        let _ = child.wait().await;
    });
    Ok(Stdio::from(OwnedFd::from(worker)))
}

pub struct Guard(Option<UnixStream>);
impl Guard {
    pub fn inherited(required: bool) -> Result<Self> {
        let io = if required {
            Some(socket(std::io::stdout())?)
        } else {
            None
        };
        Ok(Self(io))
    }
    pub async fn arm(&mut self, expires: i64, credential: &[u8; 32], pooled: bool) -> Result<()> {
        if let Some(io) = &mut self.0 {
            io.write_i64(expires).await?;
            io.write_u8(u8::from(pooled)).await?;
            io.write_all(credential).await?;
            ensure!(
                io.read_i64().await? == expires,
                "watchdog did not confirm cutoff"
            );
        }
        Ok(())
    }
    pub async fn disarm(&mut self) -> Result<()> {
        if let Some(io) = &mut self.0 {
            io.write_i64(0).await?;
            ensure!(io.read_i64().await? == 0, "watchdog did not confirm disarm");
        }
        Ok(())
    }
    pub async fn lost(&self) {
        if let Some(io) = &self.0 {
            // Outside a cutoff handshake there is never data on this channel.
            let _ = io.readable().await;
            // Tokio may still report readiness after the last acknowledgement.
            let mut byte = [0];
            while matches!(io.try_read(&mut byte),Err(e) if e.kind()==std::io::ErrorKind::WouldBlock)
            {
                if io.readable().await.is_err() {
                    break;
                }
            }
        } else {
            std::future::pending::<()>().await;
        }
    }
}

pub async fn serve() -> Result<()> {
    let mut io = socket(std::io::stdin())?;
    let mut kill = std::fs::File::from(std::io::stdout().as_fd().try_clone_to_owned()?);
    // No stdout logging in this process. stdout is the kernel revocation handle.
    let result = monitor(&mut io).await;
    if let Err(error) = result {
        kill.write_all(b"1")
            .context("watchdog could not terminate the VM cgroup")?;
        eprintln!("watchdog revoked this VM: {error:#}");
    }
    Ok(())
}

// A grant is pinned by file description. Deleting its directory entry revokes
// the lease, even if another file is later installed under the same name.
struct Grant {
    credential: File,
    path: PathBuf,
    pooled: bool,
}
impl Grant {
    async fn read(io: &mut UnixStream) -> Result<Self> {
        let pooled = io.read_u8().await?;
        ensure!(pooled <= 1, "invalid lease scope");
        let mut id = [0u8; 32];
        io.read_exact(&mut id).await?;
        let path = Path::new("credentials").join(hex::encode(id));
        let credential =
            crate::config::open_grant(&path).context("lease credential unavailable")?;
        Ok(Self {
            credential,
            path,
            pooled: pooled == 1,
        })
    }
    fn validate(&self) -> Result<()> {
        crate::config::validate_grant(&self.credential)?;
        let pinned = self.credential.metadata()?;
        let current = self
            .path
            .symlink_metadata()
            .context("lease credential removed")?;
        ensure!(
            current.is_file() && current.ino() == pinned.ino() && current.dev() == pinned.dev(),
            "lease credential replaced"
        );
        ensure!(
            !self.pooled || !crate::config::pool_paused(Path::new(".")),
            "pool paused"
        );
        Ok(())
    }
}

async fn monitor(io: &mut UnixStream) -> Result<()> {
    loop {
        let expires = match io.read_i64().await {
            Ok(ts) => ts,
            Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(()),
            Err(e) => return Err(e.into()),
        };
        let left = expires.checked_sub(now_ms()).unwrap_or_default();
        ensure!((1..=3_600_000).contains(&left), "invalid lease deadline");
        let end = Instant::now() + Duration::from_millis(left as u64);
        let grant = timeout(Duration::from_secs(1), Grant::read(io)).await??;
        grant.validate()?;
        timeout(Duration::from_secs(1), io.write_i64(expires)).await??;
        // Keep a single read future so an interrupted partial message cannot
        // become a second cutoff. A live lease can only be disarmed, never extended.
        let disarm = io.read_i64();
        tokio::pin!(disarm);
        loop {
            grant.validate()?;
            ensure!(
                now_ms() < expires && Instant::now() < end,
                "enforcing lease cutoff"
            );
            tokio::select! {
                result=&mut disarm=>{
                    ensure!(result?==0,"cannot extend live lease");
                    break;
                }
                _=tokio::time::sleep_until(end)=>anyhow::bail!("enforcing lease cutoff"),
                _=tokio::time::sleep(Duration::from_millis(100))=>(),
            }
        }
        timeout(Duration::from_secs(1), io.write_i64(0)).await??;
    }
}

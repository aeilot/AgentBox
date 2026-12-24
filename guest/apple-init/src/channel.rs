//! A bounded virtio console transport. There is one reader in PID 1.
use agentbox_apple_init::{CHUNK, Frames};
use anyhow::{Result, bail, ensure};
use nix::poll::{PollFd, PollFlags as P, poll};
use serde_json::Value;
use std::{
    fs::{File, OpenOptions},
    io::{self, Read, Write},
    os::{
        fd::AsFd,
        unix::fs::{FileTypeExt, MetadataExt},
    },
    time::{Duration, Instant},
};

pub struct Channel {
    pub port: File,
    pub frames: Frames,
    empty: bool,
}

fn port() -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/vport0p1")
}

impl Channel {
    pub fn open() -> Result<Self> {
        Ok(Self {
            port: port()?,
            frames: Frames::default(),
            empty: false,
        })
    }
    pub fn send(&mut self, value: Value) -> Result<()> {
        let mut line = serde_json::to_vec(&value)?;
        line.push(b'\n');
        self.port.write_all(&line)?;
        Ok(())
    }
    fn flags(&self, ms: u16) -> Result<P> {
        let mut p = [PollFd::new(self.port.as_fd(), P::POLLIN)];
        poll(&mut p, ms)?;
        Ok(p[0].revents().unwrap_or(P::POLLERR))
    }
    pub fn read(&mut self, live: bool) -> Result<()> {
        let mut bytes = [0; CHUNK];
        let len = self.port.read(&mut bytes)?;
        if len == 0 {
            // A live VZ descriptor can deliver one empty buffer between
            // pages. Never accept it during admission or on disconnect.
            let flags = self.flags(0)?;
            ensure!(
                live && !self.empty && (flags.is_empty() || flags == P::POLLIN),
                "closed or noisy port"
            );
            self.empty = true;
        } else {
            self.empty = false;
            self.frames.push(&bytes[..len])?;
        }
        Ok(())
    }
    pub fn handshake(&mut self) -> Result<Option<Vec<u8>>> {
        loop {
            let flags = self.flags(20)?;
            if flags.is_empty() {
                continue;
            }
            if flags == P::POLLIN {
                self.read(false)?;
                if let Some(frame) = self.frames.take() {
                    ensure!(self.frames.clean(), "residual admission bytes");
                    return Ok(Some(frame));
                }
            } else {
                ensure!(
                    (flags == P::POLLHUP || flags == (P::POLLHUP | P::POLLIN))
                        && self.frames.clean(),
                    "unexpected port state"
                );
                if flags.contains(P::POLLIN) {
                    ensure!(
                        self.port.read(&mut [0u8])? == 0,
                        "data on disconnected port"
                    );
                }
                return Ok(None);
            }
        }
    }
    pub fn reconnect(&mut self) -> Result<()> {
        let old = self.port.metadata()?;
        let deadline = Instant::now() + Duration::from_secs(1);
        loop {
            match port() {
                Ok(file) => {
                    let m = file.metadata()?;
                    ensure!(
                        m.file_type().is_char_device()
                            && m.dev() == old.dev()
                            && m.rdev() == old.rdev()
                            && m.ino() != old.ino()
                            && m.uid() == 0
                            && m.mode() & 0o007 == 0,
                        "invalid replacement port"
                    );
                    self.port = file;
                    return Ok(());
                }
                Err(e) if matches!(e.raw_os_error(), Some(libc::ENOENT | libc::ENXIO)) => {
                    if Instant::now() >= deadline {
                        bail!("lost console");
                    }
                    std::thread::sleep(Duration::from_micros(250));
                }
                Err(e) => return Err(e.into()),
            }
        }
    }
}

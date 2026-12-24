//! Launch one unprivileged process tree and bound both directions of I/O.
use crate::channel::Channel;
use agentbox_apple_init::{CHUNK, Context, MAX_PENDING, Window};
use anyhow::{Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use nix::{
    fcntl::{FcntlArg, OFlag, fcntl},
    pty::{Winsize, openpty},
    sys::signal::{Signal, killpg},
    unistd::Pid,
};
use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    ffi::CString,
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    os::{
        fd::{AsRawFd, RawFd},
        unix::process::CommandExt,
    },
    process::{Command, Stdio},
};

pub struct Job {
    pub id: String,
    pub group: String,
    pub pid: Pid,
    pub status: Option<i32>,
    pub input: Option<File>,
    pub streams: [Option<File>; 2],
    pub terminal: bool,
    pending: VecDeque<u8>,
    eof: bool,
}

#[derive(Debug)]
pub struct ExecError(pub io::Error);
impl std::fmt::Display for ExecError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("program launch failed")
    }
}
impl std::error::Error for ExecError {}

pub fn reply(channel: &mut Channel, epoch: &str, id: &str, body: Value) -> Result<()> {
    channel.send(json!({"epoch":epoch,"execution":id,"body":body}))
}

fn size(w: Window) -> Result<Winsize> {
    ensure!(w.valid(), "invalid terminal size");
    Ok(Winsize {
        ws_row: w.rows,
        ws_col: w.cols,
        ws_xpixel: 0,
        ws_ypixel: 0,
    })
}

// All strings and descriptors are prepared before the fork. No heap allocation
// or lookups through untrusted paths with elevated credentials in this hook.
fn enter(parts: &[CString], cgroup: RawFd, pty: bool) -> io::Result<()> {
    fn check(rc: i32) -> io::Result<i32> {
        if rc < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(rc)
        }
    }
    // SAFETY: all pointers refer to live stack values or captured CStrings.
    // This hook runs after stdio setup, in the single-threaded child only.
    unsafe {
        let mut mask = std::mem::zeroed::<libc::sigset_t>();
        check(libc::sigemptyset(&mut mask))?;
        check(libc::sigprocmask(
            libc::SIG_SETMASK,
            &mask,
            std::ptr::null_mut(),
        ))?;
        check(libc::setsid())?;
        check(libc::setgroups(0, std::ptr::null()))?;
        if libc::write(cgroup, b"0".as_ptr().cast(), 1) != 1 {
            return Err(io::Error::from_raw_os_error(libc::EIO));
        }
        if pty {
            check(libc::ioctl(0, libc::TIOCSCTTY, 0))?;
        }
        check(libc::syscall(
            libc::SYS_close_range,
            3u32,
            u32::MAX,
            libc::CLOSE_RANGE_CLOEXEC,
        ) as i32)?;
        for (resource, limit) in [
            (libc::RLIMIT_NOFILE, 256),
            (libc::RLIMIT_NPROC, 128),
            (libc::RLIMIT_CORE, 0),
            (libc::RLIMIT_FSIZE, 64 << 20),
        ] {
            check(libc::setrlimit(
                resource,
                &libc::rlimit {
                    rlim_cur: limit,
                    rlim_max: limit,
                },
            ))?;
        }
        check(libc::setresgid(65534, 65534, 65534))?;
        check(libc::setresuid(65534, 65534, 65534))?;
        libc::umask(0o077);
        let flags = libc::O_PATH | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
        let mut fd = check(libc::open(c"/workspace".as_ptr(), flags))?;
        for part in parts {
            let next = check(libc::openat(fd, part.as_ptr(), flags))?;
            check(libc::close(fd))?;
            fd = next;
        }
        check(libc::fchdir(fd))?;
        check(libc::close(fd))?;
    }
    Ok(())
}

impl Job {
    pub fn spawn(
        id: String,
        group: String,
        argv: Vec<String>,
        ctx: Context,
        window: Option<Window>,
    ) -> Result<Self> {
        ensure!(
            ctx.permitted()
                && !argv.is_empty()
                && !argv[0].is_empty()
                && argv[0] != "/agentbox/application"
                && !argv.iter().any(|a| a.contains('\0')),
            "invalid exec context"
        );
        let parts = ctx
            .directory()?
            .into_iter()
            .map(CString::new)
            .collect::<Result<Vec<_>, _>>()?;
        let mut cmd = Command::new(&argv[0]);
        cmd.args(&argv[1..])
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .env("HOME", "/workspace")
            .env("LANG", "C.UTF-8")
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .envs(ctx.env);
        let tty = window.is_some();
        let master = if let Some(w) = window {
            let pair = openpty(Some(&size(w)?), None)?;
            let slave = File::from(pair.slave);
            cmd.stdin(slave.try_clone()?)
                .stdout(slave.try_clone()?)
                .stderr(slave);
            Some(File::from(pair.master))
        } else {
            cmd.stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            None
        };
        let cgroup = OpenOptions::new()
            .write(true)
            .open(format!("{group}/cgroup.procs"))?;
        // SAFETY: enter uses only raw, fallible syscalls and prebuilt paths.
        unsafe {
            // Preserve a distinct error for pre-exec policy failures. The
            // parent must not report a missing cwd as a missing executable.
            cmd.pre_exec(move || {
                enter(&parts, cgroup.as_raw_fd(), tty)
                    .map_err(|_| io::Error::from_raw_os_error(libc::EINVAL))
            });
        }
        let proc = match cmd.spawn() {
            Ok(p) => p,
            Err(e) if e.raw_os_error() == Some(libc::EINVAL) => return Err(e.into()),
            Err(e) => return Err(ExecError(e).into()),
        };
        let pid = Pid::from_raw(proc.id() as i32);
        // Each child (including adopted descendants) is reaped centrally
        // with waitpid. All fallible setup after spawn is fatal to PID 1.
        let (input, output, error) = if let Some(master) = master {
            (master.try_clone().expect("pty input"), master, None)
        } else {
            use std::os::fd::OwnedFd;
            (
                File::from(OwnedFd::from(proc.stdin.expect("stdin"))),
                File::from(OwnedFd::from(proc.stdout.expect("stdout"))),
                Some(File::from(OwnedFd::from(proc.stderr.expect("stderr")))),
            )
        };
        fcntl(&input, FcntlArg::F_SETFL(OFlag::O_NONBLOCK)).expect("nonblocking input");
        Ok(Self {
            id,
            group,
            pid,
            status: None,
            input: Some(input),
            streams: [Some(output), error],
            terminal: tty,
            pending: VecDeque::new(),
            eof: false,
        })
    }

    pub fn kill_tree(&self) -> Result<()> {
        fs::write(format!("{}/cgroup.kill", self.group), b"1")?;
        Ok(())
    }
    pub fn drained(&self) -> Result<bool> {
        if self.status.is_none() || self.streams.iter().any(Option::is_some) {
            return Ok(false);
        }
        Ok(fs::read_to_string(format!("{}/cgroup.events", self.group))?
            .lines()
            .any(|s| s == "populated 0"))
    }
    pub fn signal(&self, number: i32) -> Result<()> {
        ensure!(
            matches!(number, 1 | 2 | 3 | 9 | 10 | 12 | 15 | 18 | 19),
            "invalid signal"
        );
        if self.status.is_none() {
            match killpg(self.pid, Signal::try_from(number)?) {
                Ok(()) | Err(nix::errno::Errno::ESRCH) => (),
                Err(e) => return Err(e.into()),
            }
        }
        Ok(())
    }
    pub fn resize(&self, w: Window) -> Result<()> {
        ensure!(self.terminal, "not a terminal");
        if let Some(master) = &self.streams[0] {
            let size = size(w)?;
            // SAFETY: live PTY descriptor and correct Linux winsize structure.
            ensure!(
                unsafe { libc::ioctl(master.as_raw_fd(), libc::TIOCSWINSZ, &size) } == 0,
                "resize failed"
            );
        }
        Ok(())
    }
    fn credit(&self, ch: &mut Channel, epoch: &str, n: usize) -> Result<()> {
        reply(ch, epoch, &self.id, json!({"event":"consumed","size":n}))
    }
    pub fn close(&mut self, ch: &mut Channel, epoch: &str) -> Result<()> {
        if !self.pending.is_empty() {
            self.credit(ch, epoch, self.pending.len())?;
            self.pending.clear();
        }
        self.input = None;
        Ok(())
    }
    pub fn queue(&mut self, ch: &mut Channel, epoch: &str, data: &str) -> Result<()> {
        let bytes = STANDARD.decode(data)?;
        if self.eof || self.input.is_none() {
            return self.credit(ch, epoch, bytes.len());
        }
        ensure!(
            bytes.len() <= MAX_PENDING - self.pending.len(),
            "stdin credit exceeded"
        );
        self.pending.extend(bytes);
        Ok(())
    }
    pub fn eof(&mut self) {
        self.eof = true;
    }
    pub fn wants_write(&self) -> bool {
        self.input.is_some() && (self.eof || !self.pending.is_empty())
    }

    pub fn flush(&mut self, ch: &mut Channel, epoch: &str) -> Result<()> {
        if !self.wants_write() {
            return Ok(());
        }
        let end = self.pending.is_empty();
        if end && !self.terminal {
            return self.close(ch, epoch);
        }
        let data = if end {
            &[4u8][..]
        } else {
            self.pending.as_slices().0
        };
        match self.input.as_mut().unwrap().write(data) {
            Ok(0) => anyhow::bail!("empty input write"),
            Ok(_) if end => self.close(ch, epoch),
            Ok(n) => {
                self.pending.drain(..n);
                self.credit(ch, epoch, n)?;
                if self.eof && self.pending.is_empty() && !self.terminal {
                    self.close(ch, epoch)?;
                }
                Ok(())
            }
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => Ok(()),
            Err(e) if matches!(e.raw_os_error(), Some(libc::EPIPE | libc::EIO)) => {
                self.close(ch, epoch)
            }
            Err(e) => Err(e.into()),
        }
    }

    pub fn drain(&mut self, ch: &mut Channel, epoch: &str, index: usize) -> Result<()> {
        let Some(pipe) = &mut self.streams[index] else {
            return Ok(());
        };
        let mut bytes = [0; CHUNK];
        let len = match pipe.read(&mut bytes) {
            Ok(n) => n,
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => return Ok(()),
            Err(e) if self.terminal && e.raw_os_error() == Some(libc::EIO) => 0,
            Err(e) => return Err(e.into()),
        };
        if len == 0 {
            self.streams[index] = None;
            return Ok(());
        }
        let event = if index == 0 { "stdout" } else { "stderr" };
        reply(
            ch,
            epoch,
            &self.id,
            json!({"event":event,"data":STANDARD.encode(&bytes[..len])}),
        )
    }
}

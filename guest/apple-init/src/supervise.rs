//! Single-threaded I/O, lifetime and descendant management. A generation
//! cannot change while any process tree, byte or service is still active.
use crate::{
    channel::Channel,
    child::{Job, reply},
};
use agentbox_apple_init::{Barrier, Command as Input, LANES, Request, Window, id};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use nix::{
    errno::Errno,
    poll::{PollFd, PollFlags as P, PollTimeout, poll},
    sys::{
        signal::{SigSet, Signal},
        signalfd::{SfdFlags, SignalFd},
        wait::{WaitPidFlag, WaitStatus, waitpid},
    },
    unistd::Pid,
};
use serde_json::json;
use std::{fs, os::fd::AsFd};

enum Source {
    Port,
    Signal,
    Input(usize),
    Output(usize, usize),
}

#[derive(Default)]
struct Lane {
    last: Option<String>,
    active: Option<Job>,
}

struct Supervisor {
    channel: Channel,
    epoch: String,
    lanes: [Lane; 2 + LANES],
    signals: SignalFd,
    sealed: bool,
}

impl Supervisor {
    fn events(&self) -> Result<Vec<Source>> {
        let mut sources = vec![Source::Port, Source::Signal];
        let mut fds = vec![
            PollFd::new(self.channel.port.as_fd(), P::POLLIN),
            PollFd::new(self.signals.as_fd(), P::POLLIN),
        ];
        let mut active = false;
        for (i, lane) in self.lanes.iter().enumerate() {
            let Some(job) = lane.active.as_ref() else {
                continue;
            };
            active = true;
            if let Some(input) = &job.input
                && job.wants_write()
            {
                fds.push(PollFd::new(input.as_fd(), P::POLLOUT));
                sources.push(Source::Input(i));
            }
            for (j, pipe) in job.streams.iter().enumerate() {
                if let Some(pipe) = pipe {
                    fds.push(PollFd::new(pipe.as_fd(), P::POLLIN));
                    sources.push(Source::Output(i, j));
                }
            }
        }
        let timeout = if active {
            PollTimeout::from(30u16)
        } else {
            PollTimeout::NONE
        };
        poll(&mut fds[..], timeout)?;
        let mut ready = vec![];
        for (fd, source) in fds.into_iter().zip(sources) {
            let flags = fd.revents().context("unsupported event")?;
            ensure!(!flags.contains(P::POLLNVAL), "invalid poll fd");
            if !flags.is_empty() {
                if matches!(source, Source::Port | Source::Signal) {
                    ensure!(flags == P::POLLIN, "control or signal disconnect");
                }
                ready.push(source);
            }
        }
        Ok(ready)
    }

    fn barrier(&mut self, req: Barrier) -> Result<()> {
        ensure!(
            req.op == "quiesce"
                && req.epoch == self.epoch
                && id(&req.nonce)
                && self.channel.frames.clean()
                && self.lanes.iter().all(|l| l.active.is_none())
                && self.lanes[1..].iter().all(|l| l.last.is_none()),
            "unsafe barrier"
        );
        self.sealed = true;
        self.channel
            .send(json!({"event":"quiesced","epoch":self.epoch,"nonce":req.nonce}))
    }

    fn route(&mut self, frame: &[u8]) -> Result<()> {
        ensure!(!self.sealed, "command after quiesce");
        let req = match serde_json::from_slice::<Request>(frame) {
            Ok(r) => r,
            Err(_) => return self.barrier(serde_json::from_slice(frame)?),
        };
        let exec = req.execution;
        ensure!(req.epoch == self.epoch && id(&exec), "stale request");
        let previous = self
            .lanes
            .iter()
            .position(|l| l.last.as_ref() == Some(&exec));
        if let Input::Exec {
            argv,
            context,
            service,
            terminal,
            lane,
        } = req.body
        {
            ensure!(previous.is_none(), "repeated command");
            let (index, group) = if let Some(lane) = lane {
                ensure!(
                    lane < LANES
                        && !service
                        && terminal.is_none()
                        && self.lanes[..2].iter().all(|j| j.last.is_none()),
                    "invalid shared lane"
                );
                let group = format!("/run/jobs/member-{lane}");
                fs::create_dir_all(&group)?;
                (lane + 2, group)
            } else {
                ensure!(
                    self.lanes[2..].iter().all(|j| j.last.is_none()),
                    "mixed lane types"
                );
                if service {
                    (1, String::from("/run/jobs/service"))
                } else {
                    (0, String::from("/run/jobs/foreground"))
                }
            };
            let target = &mut self.lanes[index];
            ensure!(target.active.is_none(), "busy command slot");
            target.last = Some(exec.clone());
            match Job::spawn(exec.clone(), group, argv, context, terminal) {
                Ok(job) => target.active = Some(job),
                Err(e) if e.is::<crate::child::ExecError>() => {
                    let detail = e.downcast::<crate::child::ExecError>()?;
                    let data = STANDARD.encode(format!("{}\n", detail.0));
                    reply(
                        &mut self.channel,
                        &self.epoch,
                        &exec,
                        json!({"event":"stderr","data":data}),
                    )?;
                    reply(
                        &mut self.channel,
                        &self.epoch,
                        &exec,
                        json!({"event":"exit","code":127}),
                    )?;
                }
                Err(_) => reply(
                    &mut self.channel,
                    &self.epoch,
                    &exec,
                    json!({"event":"context_rejected"}),
                )?,
            }
            return Ok(());
        }
        let index = previous.context("unknown command")?;
        let Some(job) = &mut self.lanes[index].active else {
            return Ok(());
        };
        match req.body {
            Input::Stdin { data } => job.queue(&mut self.channel, &self.epoch, &data)?,
            Input::Eof => job.eof(),
            Input::Signal { number } => job.signal(number)?,
            Input::Resize { rows, cols } => job.resize(Window { rows, cols })?,
            Input::Cancel => job.kill_tree()?,
            Input::Exec { .. } => bail!("invalid command"),
        }
        Ok(())
    }

    fn reap(&mut self) -> Result<()> {
        loop {
            let (pid, code) = match waitpid(Pid::from_raw(-1), Some(WaitPidFlag::WNOHANG)) {
                Ok(WaitStatus::Exited(pid, code)) => (pid, code),
                Ok(WaitStatus::Signaled(pid, sig, _)) => (pid, -(sig as i32)),
                Ok(WaitStatus::StillAlive) | Err(Errno::ECHILD) => break,
                Err(Errno::EINTR) => continue,
                Err(e) => return Err(e.into()),
                _ => continue,
            };
            for job in self
                .lanes
                .iter_mut()
                .filter_map(|lane| lane.active.as_mut())
            {
                if job.pid == pid && job.status.is_none() {
                    job.status = Some(code);
                    job.kill_tree()?;
                    job.close(&mut self.channel, &self.epoch)?;
                    break;
                }
            }
        }
        for lane in &mut self.lanes {
            if let Some(job) = &lane.active
                && job.drained()?
            {
                reply(
                    &mut self.channel,
                    &self.epoch,
                    &job.id,
                    json!({"event":"exit","code":job.status}),
                )?;
                lane.active = None;
            }
        }
        Ok(())
    }
}

pub fn run(channel: Channel, epoch: String) -> Result<()> {
    let mut mask = SigSet::empty();
    mask.add(Signal::SIGCHLD);
    mask.thread_block()?;
    let signals = SignalFd::with_flags(&mask, SfdFlags::SFD_CLOEXEC | SfdFlags::SFD_NONBLOCK)?;
    let mut sup = Supervisor {
        channel,
        epoch,
        signals,
        lanes: Default::default(),
        sealed: false,
    };
    loop {
        for event in sup.events()? {
            match event {
                Source::Port => {
                    sup.channel.read(!sup.sealed)?;
                    while let Some(frame) = sup.channel.frames.take() {
                        sup.route(&frame)?;
                    }
                }
                Source::Signal => while sup.signals.read_signal()?.is_some() {},
                Source::Input(i) => {
                    if let Some(job) = &mut sup.lanes[i].active {
                        job.flush(&mut sup.channel, &sup.epoch)?;
                    }
                }
                Source::Output(i, j) => {
                    if let Some(job) = &mut sup.lanes[i].active {
                        job.drain(&mut sup.channel, &sup.epoch, j)?;
                    }
                }
            }
        }
        sup.reap()?;
    }
}

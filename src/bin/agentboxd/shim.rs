//! One private controller per VM. A daemon crash does not close the active client stream.
use super::{
    transfer,
    vm::{Image, Progress, Proof, Stage, Stall, Vm},
};
use agentbox::protocol::{self as wire, Decoder, Error, Event, Input, Response, send};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{path::Path, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt, BufReader},
    net::{UnixListener, UnixStream},
    time::{Instant, interval, timeout},
};

const IO_LIMIT: Duration = Duration::from_secs(3);
pub const PUBLISHED: u8 = b'\n';
const MAX_OUTPUT: usize = 64 * 1024 * 1024;
mod bridge;
mod journal;
mod streams;
use bridge::Bridge;
use journal::Jobs;
use streams::Streams;
pub use streams::{LANES, Member};

#[derive(Serialize, Deserialize)]
pub struct Boot {
    pub image: Image,
    #[serde(default)]
    pub trace_vm: bool,
    pub reusable: bool,
    pub template_digest: Option<String>,
    pub pooled: bool,
    pub slot: String,
    pub idle_s: u32,
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
pub enum Control {
    Status,
    Job {
        lease: String,
        #[serde(rename = "operation")]
        action: wire::JobAction,
        fresh: String,
    },
    Bind {
        lease: String,
        generation: u64,
    },
    Activate {
        lease: String,
        until_ms: i64,
        credential: [u8; 32],
        #[serde(default)]
        shared: bool,
    },
    CloseMember {
        lease: String,
        member: Member,
    },
    Rotate {
        lease: String,
        previous: String,
        next: String,
    },
    Forward {
        lease: String,
        port: u16,
        credential: [u8; 32],
    },
    Run {
        lease: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        member: Option<Member>,
        argv: Vec<String>,
        context: wire::ExecOptions,
        timeout_s: u32,
        execution: String,
    },
    Drain {
        lease: String,
    },
    Reset {
        generation: u64,
    },
    Destroy,
}

#[derive(Serialize, Deserialize, Debug, Clone)]
#[serde(deny_unknown_fields)]
pub struct Status {
    pub slot: String,
    pub phase: String,
    pub shim_pid: u32,
    pub until_ms: Option<i64>,
    pub lease: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub handle: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub job: Option<Response>,
    pub proof: Proof,
}

// The daemon can be one release ahead of an old shim during recovery.
// Keep successful status frames unchanged. Never forward arbitrary error
// strings from a guest or QMP to the host journal or the lease holder.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rejection {
    pub failed: Stage,
    pub errno: Option<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stalled: Option<Stall>,
}

impl std::fmt::Display for Rejection {
    fn fmt(&self, out: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(out, "shim rejected operation at {}", self.failed)?;
        if let Some(code) = self.errno {
            write!(out, " (errno {code})")?;
        }
        if let Some(stall) = &self.stalled {
            write!(out, " ({stall:?})")?;
        }
        Ok(())
    }
}

impl std::error::Error for Rejection {}

#[derive(Deserialize)]
#[serde(untagged)]
enum Reply {
    Status(Box<Status>),
    Rejected(Rejection),
}

pub async fn call(dir: &Path, action: Control, client: Option<&UnixStream>) -> Result<Status> {
    let mut connection = UnixStream::connect(dir.join("shim.sock")).await?;
    transfer::pass(&connection, client).await?;
    send(&mut connection, &action).await?;
    match Decoder::default()
        .receive(&mut BufReader::new(connection))
        .await?
    {
        Reply::Status(status) => Ok(*status),
        Reply::Rejected(error) => Err(error.into()),
    }
}

struct Session {
    serial: i64,
    execution: String,
    stream: Option<BufReader<UnixStream>>,
    decoder: Decoder,
    deadline: Instant,
    cancelling: bool,
    output: usize,
    input_closed: bool,
    in_flight: usize,
    cutoff: Instant,
}

impl Session {
    async fn input(&mut self) -> wire::Result<Input> {
        // Credits are returned only after the guest wrote or discarded bytes.
        // A client that writes ahead eventually blocks on its socket.
        if self.input_closed || self.in_flight > 128 * 1024 - wire::MAX_CHUNK {
            return std::future::pending().await;
        }
        match &mut self.stream {
            Some(io) => self.decoder.receive(io).await,
            None => std::future::pending().await,
        }
    }
    async fn emit(&mut self, event: &Event) {
        if let Some(io) = &mut self.stream
            && !matches!(
                timeout(
                    IO_LIMIT.min(self.cutoff.saturating_duration_since(Instant::now())),
                    send(io.get_mut(), event)
                )
                .await,
                Ok(Ok(()))
            )
        {
            self.stream = None;
        }
        if matches!(event, Event::Exit { .. } | Event::Failed { .. })
            && let Some(mut io) = self.stream.take()
        {
            // A fast exit can race the caller's first EOF. Closing a Unix
            // socket with unread input can reset the peer before it reads
            // the terminal event. Never pass late bytes to another command.
            let _ = io.get_mut().shutdown().await;
            tokio::spawn(async move {
                let mut tail = io.take(512 * 1024);
                let _ = timeout(
                    Duration::from_millis(250),
                    tokio::io::copy(&mut tail, &mut tokio::io::sink()),
                )
                .await;
            });
        }
    }
}

struct Worker {
    boot: Boot,
    vm: Vm,
    guard: crate::guard::Guard,
    phase: &'static str,
    lease: Option<String>,
    handle: Option<String>,
    cutoff: Instant,
    wall_deadline: Option<i64>,
    streams: Streams,
    jobs: Jobs,
    bridge: Option<Bridge>,
}

#[derive(Deserialize)]
#[serde(tag = "event", rename_all = "snake_case", deny_unknown_fields)]
enum GuestControl {
    Consumed { size: usize },
    ContextRejected,
}
#[derive(Deserialize)]
#[serde(untagged)]
enum GuestFrame {
    Control(GuestControl),
    Output(Event),
}

/// The virtio port lives across resets. Bind each payload to both the current
/// post-restore challenge and the invocation that owns the output stream.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    epoch: String,
    execution: String,
    body: GuestFrame,
}

enum Next {
    Request(UnixStream),
    Guest(wire::Result<Envelope>),
    Client(usize, wire::Result<Input>),
    Tick,
}

impl Worker {
    fn status(&self) -> Status {
        Status {
            slot: self.boot.slot.clone(),
            phase: self.phase.into(),
            shim_pid: std::process::id(),
            until_ms: self.wall_deadline,
            lease: self.lease.clone(),
            handle: self.handle.clone(),
            job: None,
            proof: self.vm.proof.clone(),
        }
    }
    fn active(&self, lease: &str) -> bool {
        self.handle.as_deref().or(self.lease.as_deref()) == Some(lease)
            && self.phase == "leased"
            && !self.expired()
    }
    fn expired(&self) -> bool {
        Instant::now() >= self.cutoff || self.wall_deadline.is_some_and(|d| super::now_ms() >= d)
    }
    async fn handle(&mut self, socket: &mut UnixStream, progress: &mut Progress) -> Result<bool> {
        // An interrupted daemon request before the commit frame has no effect.
        let Ok(client) = transfer::take(socket).await else {
            return Ok(true);
        };
        let Ok(action) = Decoder::default()
            .receive::<Control>(&mut BufReader::new(&mut *socket))
            .await
        else {
            return Ok(true);
        };
        ensure!(
            client.is_some() == matches!(action, Control::Run { .. } | Control::Forward { .. }),
            "unexpected descriptor"
        );
        match action {
            Control::Status => (),
            Control::Job {
                lease,
                action,
                fresh,
            } => {
                let mut status = self.status();
                let result = if !self.active(&lease) || self.boot.pooled || self.streams.shared {
                    Response::Error(Error::stale())
                } else {
                    self.job_action(action, fresh).await?
                };
                status.job = Some(result);
                let _ = send(socket, &status).await;
                return Ok(true);
            }
            Control::Bind { lease, generation }
                if self.phase == "ready" && self.vm.proof.generation == generation =>
            {
                self.lease = Some(lease);
                self.phase = "bound";
                self.cutoff = Instant::now() + Duration::from_secs(30);
            }
            Control::Activate {
                lease,
                until_ms,
                credential,
                shared,
            } if self.phase == "bound" && self.lease.as_ref() == Some(&lease) => {
                ensure!(
                    !shared
                        || (!self.boot.pooled
                            && self.boot.image.network.is_none()
                            && self.boot.image.tools.is_none()),
                    "incompatible shared lease"
                );
                self.streams.shared = shared;
                let left = until_ms - super::now_ms();
                ensure!(left > 0, "expired before activation");
                self.cutoff = Instant::now() + Duration::from_millis(left as u64);
                self.wall_deadline = Some(until_ms);
                self.guard
                    .arm(until_ms, &credential, self.boot.pooled)
                    .await?;
                self.vm.resume().await?;
                if let Some(policy) = self.boot.image.network.clone() {
                    ensure!(
                        !self.boot.pooled && !self.boot.reusable,
                        "network needs private lease"
                    );
                    self.bridge =
                        Some(timeout(IO_LIMIT, Bridge::start(policy, credential)).await??);
                }
                self.phase = "leased";
            }
            Control::Rotate {
                lease,
                previous,
                next,
            } if !self.boot.pooled
                && self.bridge.is_none()
                && self.lease.as_ref() == Some(&lease)
                && self.active(&previous)
                && !self.streams.shared
                && !self.streams.running()
                && !self.jobs.running() =>
            {
                self.jobs = Jobs::default();
                self.handle = Some(next);
            }
            Control::Forward {
                lease,
                port,
                credential,
            } => {
                let mut stream = client.context("missing port stream")?;
                if self.active(&lease)
                    && let Some(b) = &self.bridge
                {
                    b.forward(port, credential, stream).await;
                } else {
                    let _ = send(&mut stream, &Response::Error(Error::stale())).await;
                }
            }
            Control::CloseMember { lease, member } => {
                let mut status = self.status();
                let lane = member.lane;
                let answer = if !self.active(&lease)
                    || !self.streams.shared
                    || lane >= LANES
                    || member.serial <= 0
                {
                    Response::Error(Error::stale())
                } else {
                    self.streams.closed[lane] = self.streams.closed[lane].max(member.serial);
                    let pending = self.streams.active[lane]
                        .as_ref()
                        .is_some_and(|s| s.serial <= member.serial);
                    if pending {
                        let s = self.streams.active[lane].as_mut().unwrap();
                        if !s.cancelling {
                            s.emit(&Event::Failed {
                                error: Error::stale(),
                            })
                            .await;
                            s.cancelling = true;
                            s.deadline = Instant::now() + IO_LIMIT;
                            self.guest_input(lane, Input::Cancel).await?;
                        }
                    }
                    Response::Ok(json!({"closed":!pending}))
                };
                status.job = Some(answer);
                let _ = send(socket, &status).await;
                return Ok(true);
            }
            Control::Run {
                lease,
                member,
                argv,
                context,
                timeout_s,
                execution,
            } => {
                let mut stream = client.context("missing exec stream")?;
                let Some(lane) = self.streams.lane(member).filter(|_| self.active(&lease)) else {
                    let _ = send(&mut stream, &Response::Error(Error::stale())).await;
                    return Ok(true);
                };
                if self.streams.active[lane].is_some() || self.jobs.foreground_running() {
                    let _ = send(
                        &mut stream,
                        &Response::Error(Error::new("Busy", "agent already has an active command")),
                    )
                    .await;
                } else {
                    let mut body = json!({"op":"exec","argv":argv,"context":context});
                    if member.is_some() {
                        body["lane"] = json!(lane);
                    }
                    send(
                        self.vm.guest.get_mut(),
                        &json!({
                            "epoch":self.vm.proof.verification, "execution":execution,
                            "body":body
                        }),
                    )
                    .await?;
                    let acknowledged =
                        send(&mut stream, &Response::Ok(json!({"execution":execution})))
                            .await
                            .is_ok();
                    self.streams.active[lane] = Some(Session {
                        serial: member.map_or(0, |m| m.serial),
                        execution,
                        stream: acknowledged.then(|| BufReader::new(stream)),
                        decoder: Decoder::default(),
                        deadline: Instant::now() + Duration::from_secs(timeout_s as u64),
                        cancelling: false,
                        output: 0,
                        input_closed: false,
                        in_flight: 0,
                        cutoff: self.cutoff,
                    });
                    if !acknowledged {
                        self.guest_input(lane, Input::Eof).await?;
                    }
                }
            }
            Control::Drain { lease } if self.lease.as_ref() == Some(&lease) => {
                if let Some(bridge) = self.bridge.take() {
                    bridge.close().await?;
                }
                // A non-reusable guest can be paused and settled even with
                // live processes. No queued input will survive destruction.
                if self.jobs.running() && self.boot.reusable {
                    return Ok(false);
                }
                self.jobs = Jobs::default();
                for mut session in self.streams.active.iter_mut().filter_map(Option::take) {
                    session
                        .emit(&Event::Failed {
                            error: Error::stale(),
                        })
                        .await;
                    if self.boot.reusable {
                        return Ok(false);
                    }
                }
                if self.phase == "leased" {
                    if self.boot.reusable {
                        progress.during(Stage::Quiesce, self.vm.quiesce()).await?;
                    }
                    progress.during(Stage::DrainPause, self.vm.pause()).await?;
                    progress.during(Stage::Disarm, self.guard.disarm()).await?;
                }
                self.phase = "drained";
                self.wall_deadline = None;
                self.cutoff = Instant::now() + Duration::from_secs(30);
            }
            Control::Reset { generation }
                if self.boot.reusable
                    && self.phase == "drained"
                    && self.vm.proof.generation == generation =>
            {
                self.vm.reset(progress).await?;
                self.lease = None;
                self.handle = None;
                self.phase = "ready";
                self.cutoff = Instant::now() + Duration::from_secs(self.boot.idle_s as u64);
            }
            Control::Destroy => return Ok(false),
            _ => (),
        }
        // If the control plane died after the operation, a reconnect can still query it.
        let _ = send(socket, &self.status()).await;
        Ok(true)
    }

    async fn guest_input(&mut self, lane: usize, input: Input) -> Result<()> {
        let budget = IO_LIMIT.min(self.cutoff.saturating_duration_since(Instant::now()));
        let session = self.streams.active[lane]
            .as_ref()
            .context("input without execution")?;
        let msg =
            json!({"epoch":self.vm.proof.verification, "execution":session.execution,"body":input});
        timeout(budget, send(self.vm.guest.get_mut(), &msg)).await??;
        Ok(())
    }

    async fn loop_until_exit(&mut self, listener: UnixListener) -> Result<()> {
        let mut watchdog = interval(Duration::from_millis(100));
        loop {
            let incoming = tokio::select! {
                _=tokio::time::sleep_until(self.cutoff)=>break,
                _=self.guard.lost()=>break,
                _=watchdog.tick()=>Next::Tick,
                conn=listener.accept()=>Next::Request(conn?.0),
                msg=self.vm.decoder.receive(&mut self.vm.guest),if self.streams.running() || self.jobs.running()=>Next::Guest(msg),
                (lane,input)=self.streams.read(),if self.streams.running()=>Next::Client(lane,input),
            };
            if self.expired() || !self.vm.alive()? {
                break;
            }
            match incoming {
                Next::Request(mut socket) => {
                    let limit = Duration::from_secs(15)
                        .min(self.cutoff.saturating_duration_since(Instant::now()));
                    let mut progress = Progress::new(self.boot.trace_vm);
                    match timeout(limit, self.handle(&mut socket, &mut progress))
                        .await
                        .context(Stage::Timeout)
                        .and_then(|outcome| outcome)
                    {
                        Ok(true) => (),
                        Ok(false) => break,
                        Err(error) => {
                            if let Some(&failed) = error.downcast_ref::<Stage>() {
                                let diagnostic = Rejection {
                                    failed,
                                    stalled: progress.stalled(),
                                    errno: error
                                        .downcast_ref::<std::io::Error>()
                                        .and_then(std::io::Error::raw_os_error),
                                };
                                let _ = timeout(
                                    Duration::from_millis(100),
                                    send(&mut socket, &diagnostic),
                                )
                                .await;
                            }
                            return Err(error);
                        }
                    }
                }
                Next::Guest(msg) => {
                    let frame = msg?;
                    ensure!(
                        frame.epoch == self.vm.proof.verification,
                        "wrong guest epoch"
                    );
                    if self.jobs.accept(&frame.execution, &frame.body)? {
                        continue;
                    }
                    let lane = self
                        .streams
                        .locate(&frame.execution)
                        .context("unknown execution")?;
                    let session = self.streams.active[lane].as_mut().unwrap();
                    ensure!(
                        frame.epoch == self.vm.proof.verification
                            && frame.execution == session.execution,
                        "guest response outside current execution"
                    );
                    let event = match frame.body {
                        GuestFrame::Control(GuestControl::ContextRejected) => {
                            session
                                .emit(&Event::Failed {
                                    error: Error::invalid(
                                        "unavailable command directory or environment",
                                    ),
                                })
                                .await;
                            self.streams.active[lane] = None;
                            continue;
                        }
                        GuestFrame::Control(GuestControl::Consumed { size }) => {
                            session.in_flight = session
                                .in_flight
                                .checked_sub(size)
                                .context("invalid stdin credit")?;
                            continue;
                        }
                        GuestFrame::Output(event) => event,
                    };
                    match &event {
                        Event::Stdout { data } | Event::Stderr { data } => {
                            let len = STANDARD.decode(data)?.len();
                            ensure!(len <= wire::MAX_CHUNK, "invalid guest data size");
                            session.output += len;
                            if session.output > MAX_OUTPUT {
                                session
                                    .emit(&Event::Failed {
                                        error: Error::new(
                                            "OutputLimit",
                                            "command output exceeded limit",
                                        ),
                                    })
                                    .await;
                                break;
                            }
                        }
                        Event::Failed { .. } => anyhow::bail!("unexpected guest event"),
                        Event::Exit { .. } => (),
                    }
                    let had_stream = session.stream.is_some();
                    session.emit(&event).await;
                    if matches!(event, Event::Exit { .. }) {
                        self.streams.active[lane] = None;
                    } else if had_stream && session.stream.is_none() {
                        self.guest_input(lane, Input::Eof).await?;
                    }
                }
                Next::Client(lane, input) => {
                    let session = self.streams.active[lane].as_mut().unwrap();
                    let input = match input {
                        Ok(Input::Stdin { data }) => {
                            let size = STANDARD.decode(&data).ok().map(|v| v.len());
                            if let Some(n) = size
                                && n <= wire::MAX_CHUNK
                            {
                                if n == 0 {
                                    continue;
                                }
                                session.in_flight += n;
                                Input::Stdin { data }
                            } else {
                                session.input_closed = true;
                                session
                                    .emit(&Event::Failed {
                                        error: Error::invalid("invalid stdin chunk"),
                                    })
                                    .await;
                                session.stream = None;
                                Input::Eof
                            }
                        }
                        Ok(other) => other,
                        Err(error) => {
                            // A transport half-close ends stdin. Keep delivering output.
                            session.input_closed = true;
                            if error.code != "OutcomeUnknown" {
                                session.emit(&Event::Failed { error }).await;
                                session.stream = None;
                            }
                            Input::Eof
                        }
                    };
                    if matches!(input, Input::Cancel) {
                        let session = self.streams.active[lane].as_mut().unwrap();
                        if session.cancelling {
                            continue;
                        }
                        session.cancelling = true;
                        session.deadline = Instant::now() + IO_LIMIT;
                    }
                    self.guest_input(lane, input).await?;
                }
                Next::Tick => {
                    if self.bridge.as_ref().is_some_and(Bridge::failed) {
                        break;
                    }
                    self.expire_jobs().await?;
                    for lane in 0..LANES {
                        let Some(session) = self.streams.active[lane].as_mut() else {
                            continue;
                        };
                        if Instant::now() < session.deadline {
                            continue;
                        }
                        if session.cancelling {
                            return Ok(());
                        }
                        session.cancelling = true;
                        session.deadline = Instant::now() + IO_LIMIT;
                        self.guest_input(lane, Input::Cancel).await?;
                    }
                }
            }
        }
        Ok(())
    }
}

fn publish(dir: &Path) -> Result<UnixListener> {
    // bind(2) creates the filesystem entry before listen(2) succeeds.
    // Publish only the listening endpoint. The host sends Status exactly once.
    let pending = dir.join("shim.pending");
    let listener = UnixListener::bind(&pending)?;
    std::fs::rename(pending, dir.join("shim.sock"))?;
    Ok(listener)
}

pub async fn serve(boot: Boot) -> Result<()> {
    #[cfg(target_os = "linux")]
    if boot.image.hardened {
        crate::linux::confine(&boot.image)?;
    }
    let mut progress = Progress::new(boot.trace_vm);
    let vm = timeout(
        Duration::from_secs(50),
        Vm::boot(
            &boot.image,
            boot.reusable,
            boot.template_digest.as_deref(),
            &mut progress,
        ),
    )
    .await
    .with_context(|| format!("boot timeout at {:?}", progress.stalled()))??;
    let mut worker = Worker {
        guard: crate::guard::Guard::inherited(boot.image.hardened)?,
        cutoff: Instant::now() + Duration::from_secs(boot.idle_s as u64),
        phase: "ready",
        lease: None,
        handle: None,
        wall_deadline: None,
        streams: Streams::default(),
        jobs: Jobs::default(),
        bridge: None,
        boot,
        vm,
    };
    let listener = publish(Path::new("."))?;
    if worker.boot.image.uses_apple_guest() {
        use std::io::Write;
        std::io::stdout().lock().write_all(&[PUBLISHED])?;
    }
    let result = worker.loop_until_exit(listener).await;
    if let Some(bridge) = worker.bridge.take() {
        let _ = bridge.close().await;
    }
    worker.vm.destroy().await?;
    if worker.wall_deadline.is_some() {
        // Confirmed child exit also ends the need for an armed watchdog.
        let _ = timeout(IO_LIMIT, worker.guard.disarm()).await;
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn published_endpoint_accepts_first_call_and_returns_typed_failure() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let dir = tmp.path();
        let listener = publish(dir)?;
        assert!(!dir.join("shim.pending").exists());
        let serve = async {
            let (mut io, _) = listener.accept().await?;
            assert!(transfer::take(&io).await?.is_none());
            let control: Control = Decoder::default()
                .receive(&mut BufReader::new(&mut io))
                .await?;
            assert!(matches!(control, Control::Reset { generation: 14 }));
            send(
                &mut io,
                &Rejection {
                    failed: Stage::Copy,
                    stalled: None,
                    errno: Some(libc::ENOSPC),
                },
            )
            .await?;
            Ok::<_, anyhow::Error>(())
        };
        let (served, response) = timeout(Duration::from_secs(3), async {
            tokio::join!(serve, call(dir, Control::Reset { generation: 14 }, None))
        })
        .await?;
        served?;
        let rejection = response.unwrap_err().downcast::<Rejection>()?;
        assert!(matches!(rejection.failed, Stage::Copy));
        assert_eq!(rejection.errno, Some(libc::ENOSPC));
        Ok(())
    }

    #[test]
    fn reject_diagnostics_outside_the_fixed_vocabulary() {
        for value in [
            json!({"failed":"invalid_step","errno":null}),
            json!({"failed":"digest","errno":null,"message":"untrusted"}),
            json!({"failed":"pause","errno":"untrusted"}),
        ] {
            assert!(serde_json::from_value::<Reply>(value).is_err());
        }
    }

    #[tokio::test]
    async fn cancelled_restore_identifies_the_wait_without_logging_data() {
        let mut progress = Progress::default();
        let blocked = progress.during::<()>(Stage::Load, std::future::pending());
        assert!(timeout(Duration::from_millis(2), blocked).await.is_err());
        let fault = Rejection {
            failed: Stage::Timeout,
            errno: None,
            stalled: progress.stalled(),
        };
        let value = serde_json::to_value(fault).unwrap();
        assert_eq!(value["failed"], "timeout");
        assert_eq!(value["stalled"]["stage"], "load");
        assert!(value["stalled"]["elapsed_ms"].as_u64().is_some());
        progress
            .during(Stage::Pause, async { Ok(()) })
            .await
            .unwrap();
        assert!(progress.stalled().is_none());
    }
}

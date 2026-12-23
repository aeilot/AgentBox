//! One resumable foreground and one explicit service per private lease.
//! Sequence numbers count interleaved stdout/stderr frames, starting at zero.
use super::{Event, GuestControl, GuestFrame, IO_LIMIT, Worker};
use agentbox::protocol::{self as wire, Error, JobAction, JobInput, Response, id, send};
use anyhow::{Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{collections::VecDeque, time::Duration};
use tokio::time::{Instant, timeout};

const HISTORY_BYTES: usize = 1 << 20;
const HISTORY_FRAMES: usize = 2048;
const PAGE_BYTES: usize = 96 << 10;
const CREDIT: usize = 128 << 10;

struct Frame {
    channel: &'static str,
    data: Vec<u8>,
}

struct Job {
    execution: String,
    service: bool,
    terminal: bool,
    writer: String,
    sequence: u64,
    closed: bool,
    in_flight: usize,
    deadline: Instant,
    cancelling: bool,
    bytes: usize,
    next: u64,
    frames: VecDeque<Frame>,
    code: Option<i32>,
    error: Option<Error>,
}

impl Job {
    fn new(execution: String, service: bool, terminal: bool, timeout_s: u32) -> Self {
        Job {
            execution,
            service,
            terminal,
            writer: id(),
            sequence: 0,
            closed: false,
            in_flight: 0,
            deadline: Instant::now() + Duration::from_secs(timeout_s.into()),
            cancelling: false,
            bytes: 0,
            next: 0,
            frames: VecDeque::new(),
            code: None,
            error: None,
        }
    }
    fn running(&self) -> bool {
        self.code.is_none() && self.error.is_none()
    }
    fn first(&self) -> u64 {
        self.next - self.frames.len() as u64
    }

    fn summary(&self) -> Value {
        json!({"execution":self.execution,"service":self.service,"terminal":self.terminal,
               "running":self.running(),"first":self.first(),"end":self.next,
               "stdin_closed":self.closed,"code":self.code,"error":self.error})
    }

    fn writer(&self) -> Value {
        let mut out = self.summary();
        out["writer"] = json!(self.writer);
        out["sequence"] = json!(self.sequence);
        out
    }

    fn push(&mut self, channel: &'static str, encoded: &str) -> Result<()> {
        let data = STANDARD.decode(encoded)?;
        ensure!(
            (1..=wire::MAX_CHUNK).contains(&data.len()),
            "invalid job output size"
        );
        self.next = self.next.checked_add(1).ok_or_else(Error::internal)?;
        self.bytes += data.len();
        self.frames.push_back(Frame { channel, data });
        while self.bytes > HISTORY_BYTES || self.frames.len() > HISTORY_FRAMES {
            self.bytes -= self.frames.pop_front().unwrap().data.len();
        }
        Ok(())
    }

    fn read(&self, cursor: u64) -> wire::Result<Value> {
        if cursor > self.next {
            return Err(Error::invalid("cursor beyond output"));
        }
        let mut out = self.summary();
        let mut next = cursor.max(self.first());
        if cursor < next {
            out["lost"] = json!({"from":cursor,"to":next});
        }
        let mut total = 0;
        let mut events = Vec::new();
        for frame in self
            .frames
            .iter()
            .skip((next - self.first()) as usize)
            .take(128)
        {
            total += frame.data.len();
            if total > PAGE_BYTES {
                break;
            }
            events.push(
                json!({"seq":next,"channel":frame.channel,"data":STANDARD.encode(&frame.data)}),
            );
            next += 1;
        }
        out["events"] = Value::Array(events);
        out["next"] = json!(next);
        Ok(out)
    }

    fn input(&mut self, writer: &str, seq: u64, input: &JobInput) -> wire::Result<()> {
        if !self.running() || self.cancelling {
            return Err(Error::new("JobFinished", "job has stopped receiving input"));
        }
        if self.writer != writer || seq != self.sequence {
            return Err(Error::new("InputConflict", "stale input owner or sequence"));
        }
        match input {
            JobInput::Stdin { data } => {
                if self.closed {
                    return Err(Error::invalid("stdin is closed"));
                }
                let size = STANDARD
                    .decode(data)
                    .map_err(|_| Error::invalid("invalid stdin"))?
                    .len();
                if self.in_flight + size > CREDIT {
                    return Err(Error::new("Busy", "waiting for stdin credit"));
                }
                self.in_flight += size;
            }
            JobInput::Eof => {
                if self.closed {
                    return Err(Error::invalid("stdin is closed"));
                }
                self.closed = true;
            }
            JobInput::Resize { .. } if !self.terminal => return Err(Error::invalid("no terminal")),
            JobInput::Cancel => {
                self.cancelling = true;
                self.deadline = Instant::now() + IO_LIMIT;
            }
            _ => (),
        }
        self.sequence += 1;
        Ok(())
    }
}

#[derive(Default)]
pub(super) struct Jobs {
    foreground: Option<Job>,
    service: Option<Job>,
}
impl Jobs {
    fn all(&self) -> impl Iterator<Item = &Job> {
        self.foreground.iter().chain(&self.service)
    }
    fn all_mut(&mut self) -> impl Iterator<Item = &mut Job> {
        self.foreground.iter_mut().chain(&mut self.service)
    }
    pub(super) fn running(&self) -> bool {
        self.all().any(Job::running)
    }
    pub(super) fn foreground_running(&self) -> bool {
        self.foreground.as_ref().is_some_and(Job::running)
    }
    fn lookup(&mut self, execution: &str) -> wire::Result<&mut Job> {
        self.all_mut()
            .find(|job| job.execution == execution)
            .ok_or_else(|| Error::new("JobGone", "execution unavailable on this lease"))
    }

    pub(super) fn accept(&mut self, execution: &str, frame: &GuestFrame) -> Result<bool> {
        let Ok(job) = self.lookup(execution) else {
            return Ok(false);
        };
        ensure!(job.running(), "late job output");
        match frame {
            GuestFrame::Control(GuestControl::ContextRejected) => {
                job.error = Some(Error::invalid("unavailable command context"));
            }
            GuestFrame::Control(GuestControl::Consumed { size }) => {
                job.in_flight = job
                    .in_flight
                    .checked_sub(*size)
                    .ok_or_else(Error::internal)?;
            }
            GuestFrame::Output(Event::Exit { code }) => job.code = Some(*code),
            GuestFrame::Output(Event::Stdout { data }) => job.push("stdout", data)?,
            GuestFrame::Output(Event::Stderr { data }) => job.push("stderr", data)?,
            _ => anyhow::bail!("invalid job frame"),
        }
        Ok(true)
    }

    fn control(&mut self, action: &JobAction, fresh: &str) -> wire::Result<Value> {
        match action {
            JobAction::Read { execution, cursor } => self.lookup(execution)?.read(*cursor),
            JobAction::List => Ok(json!({"jobs":self.all().map(Job::summary).collect::<Vec<_>>()})),
            JobAction::Claim { execution } => {
                let job = self.lookup(execution)?;
                if !job.running() {
                    return Err(Error::new("JobFinished", "job exited"));
                }
                job.writer = fresh.to_owned();
                job.sequence = 0;
                Ok(job.writer())
            }
            JobAction::Input {
                execution,
                writer,
                sequence,
                input,
            } => {
                let job = self.lookup(execution)?;
                job.input(writer, *sequence, input)?;
                Ok(json!({"next":job.sequence}))
            }
            JobAction::Start { .. } => unreachable!(),
        }
    }
}

impl Worker {
    async fn job_message(&mut self, execution: &str, body: Value) -> Result<()> {
        let budget = IO_LIMIT.min(self.cutoff.saturating_duration_since(Instant::now()));
        let frame = json!({"epoch":self.vm.proof.verification,"execution":execution,"body":body});
        timeout(budget, send(self.vm.guest.get_mut(), &frame)).await??;
        Ok(())
    }

    pub(super) async fn job_action(
        &mut self,
        action: JobAction,
        fresh: String,
    ) -> Result<Response> {
        if let JobAction::Start {
            argv,
            context,
            timeout_s,
            terminal,
            service,
        } = action
        {
            let busy = if service {
                self.jobs.service.as_ref().is_some_and(Job::running)
            } else {
                self.streams.running() || self.jobs.foreground_running()
            };
            if busy {
                return Ok(Response::Error(Error::new("Busy", "job slot in use")));
            }
            self.job_message(
                &fresh,
                json!({
                    "op":"exec","argv":argv,"context":context,"service":service,"terminal":terminal
                }),
            )
            .await?;
            let job = Job::new(fresh, service, terminal.is_some(), timeout_s);
            let reply = Response::Ok(job.writer());
            if service {
                self.jobs.service = Some(job)
            } else {
                self.jobs.foreground = Some(job)
            }
            return Ok(reply);
        }
        let result = match self.jobs.control(&action, &fresh) {
            Ok(value) => value,
            Err(error) => return Ok(Response::Error(error)),
        };
        if let JobAction::Input {
            execution, input, ..
        } = action
        {
            self.job_message(&execution, json!(input)).await?;
        }
        Ok(Response::Ok(result))
    }

    pub(super) async fn expire_jobs(&mut self) -> Result<()> {
        let mut expired = vec![];
        for job in self
            .jobs
            .all_mut()
            .filter(|j| j.running() && Instant::now() >= j.deadline)
        {
            ensure!(!job.cancelling, "guest failed to cancel expired job");
            job.cancelling = true;
            job.deadline = Instant::now() + IO_LIMIT;
            expired.push(job.execution.clone());
        }
        for execution in expired {
            self.job_message(&execution, json!(JobInput::Cancel))
                .await?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bounded_history_reports_exact_half_open_gap() -> Result<()> {
        let mut j = Job::new(id(), false, false, 30);
        let block = STANDARD.encode(vec![1; wire::MAX_CHUNK]);
        for _ in 0..67 {
            j.push("stdout", &block)?;
        }
        assert_eq!(j.bytes, HISTORY_BYTES);
        let page = j.read(0)?;
        assert_eq!(page["lost"], json!({"from":0,"to":3}));
        assert_eq!(page["events"][0]["seq"], 3);
        assert_eq!(page["next"], 9);
        assert!(j.read(68).is_err());
        for _ in 0..HISTORY_FRAMES + 1 {
            j.push("stderr", "YQ==")?;
        }
        assert_eq!(j.frames.len(), HISTORY_FRAMES);
        assert_eq!(j.bytes, HISTORY_FRAMES);
        Ok(())
    }
}

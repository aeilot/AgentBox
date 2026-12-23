//! Resumable jobs on a private Agent. Reading and input ownership are independent.
use super::*;
use serde::Deserialize;
use tokio::time::sleep;

#[derive(Clone)]
pub struct JobOptions {
    pub context: ExecOptions,
    pub timeout_s: u32,
    pub terminal: Option<Window>,
    pub service: bool,
}
impl Default for JobOptions {
    fn default() -> Self {
        Self {
            context: ExecOptions::default(),
            timeout_s: 600,
            terminal: None,
            service: false,
        }
    }
}

#[derive(Clone, Debug, Deserialize)]
pub struct JobStatus {
    pub execution: String,
    pub terminal: bool,
    pub service: bool,
    pub running: bool,
    pub first: u64,
    pub end: u64,
    pub stdin_closed: bool,
    pub code: Option<i32>,
    pub error: Option<Error>,
}

#[derive(Debug)]
pub struct OutputFrame {
    pub seq: u64,
    pub channel: String,
    pub data: Vec<u8>,
}

#[derive(Debug)]
pub struct OutputPage {
    pub events: Vec<OutputFrame>,
    pub cursor: u64,
    pub lost: Option<std::ops::Range<u64>>,
    pub done: bool,
    pub status: JobStatus,
}

pub struct Job {
    pub id: String,
    pub cursor: u64,
    agent: Agent,
    writer: Option<String>,
    sequence: u64,
}

impl Agent {
    async fn job_request(&self, action: JobAction, key: Option<&str>) -> Result<Value> {
        let command = JobCommand::Job {
            group: self.group.id.clone(),
            agent: self.id.clone(),
            action,
        };
        let (value, _) = timeout(
            Duration::from_secs(30),
            self.group.client.begin(command, key.map(String::from)),
        )
        .await
        .map_err(|_| Error::unknown())??;
        Ok(value)
    }

    pub async fn start(&self, argv: &[&str], options: JobOptions, key: &str) -> Result<Job> {
        self.group.client.require("jobs").await?;
        let action = JobAction::Start {
            argv: argv.iter().map(|arg| arg.to_string()).collect(),
            context: options.context,
            timeout_s: options.timeout_s,
            terminal: options.terminal,
            service: options.service,
        };
        let result = self.job_request(action, Some(key)).await?;
        Ok(Job {
            id: string(&result, "execution")?,
            agent: self.clone(),
            cursor: 0,
            writer: Some(string(&result, "writer")?),
            sequence: 0,
        })
    }

    pub async fn jobs(&self) -> Result<Vec<JobStatus>> {
        self.group.client.require("jobs").await?;
        let mut result = self.job_request(JobAction::List, None).await?;
        serde_json::from_value(result["jobs"].take()).map_err(|_| Error::unknown())
    }

    /// A new reader has no writer until it explicitly calls `claim_input`.
    pub async fn attach(&self, execution: &str, cursor: u64) -> Result<Job> {
        let status = self
            .jobs()
            .await?
            .into_iter()
            .find(|j| j.execution == execution)
            .ok_or_else(|| Error::new("JobGone", "execution unavailable on this lease"))?;
        if cursor > status.end {
            return Err(Error::invalid("cursor beyond output"));
        }
        Ok(Job {
            id: execution.into(),
            cursor,
            agent: self.clone(),
            writer: None,
            sequence: 0,
        })
    }
}

impl Job {
    pub async fn read(&mut self) -> Result<OutputPage> {
        let mut response = self
            .agent
            .job_request(
                JobAction::Read {
                    execution: self.id.clone(),
                    cursor: self.cursor,
                },
                None,
            )
            .await?;
        let mut events = Vec::new();
        let frames = response["events"].take();
        let next = response["next"].as_u64().ok_or_else(Error::unknown)?;
        let status: JobStatus = serde_json::from_value(response).map_err(|_| Error::unknown())?;
        let lost = (self.cursor < status.first).then_some(self.cursor..status.first);
        let mut cursor = self.cursor.max(status.first);
        for frame in frames.as_array().ok_or_else(Error::unknown)? {
            let channel = string(frame, "channel")?;
            if frame["seq"].as_u64() != Some(cursor)
                || !matches!(channel.as_str(), "stdout" | "stderr")
            {
                return Err(Error::unknown());
            }
            let data = STANDARD
                .decode(string(frame, "data")?)
                .map_err(|_| Error::unknown())?;
            events.push(OutputFrame {
                seq: cursor,
                channel,
                data,
            });
            cursor += 1;
        }
        if next != cursor || cursor > status.end || status.execution != self.id {
            return Err(Error::unknown());
        }
        self.cursor = cursor;
        Ok(OutputPage {
            events,
            cursor,
            lost,
            done: !status.running && cursor == status.end,
            status,
        })
    }

    pub async fn claim_input(&mut self, key: &str) -> Result<()> {
        let result = self
            .agent
            .job_request(
                JobAction::Claim {
                    execution: self.id.clone(),
                },
                Some(key),
            )
            .await?;
        self.writer = Some(string(&result, "writer")?);
        self.sequence = 0;
        Ok(())
    }

    async fn input(&mut self, input: JobInput) -> Result<()> {
        let writer = self
            .writer
            .as_ref()
            .ok_or_else(|| Error::new("InputConflict", "claim input first"))?;
        let action = JobAction::Input {
            execution: self.id.clone(),
            writer: writer.clone(),
            sequence: self.sequence,
            input,
        };
        let result = self.agent.job_request(action, None).await?;
        self.sequence = result["next"].as_u64().ok_or_else(Error::unknown)?;
        Ok(())
    }

    pub async fn write(&mut self, bytes: &[u8]) -> Result<()> {
        for chunk in bytes.chunks(MAX_CHUNK) {
            loop {
                match self
                    .input(JobInput::Stdin {
                        data: STANDARD.encode(chunk),
                    })
                    .await
                {
                    Err(e) if e.code == "Busy" => sleep(Duration::from_millis(30)).await,
                    result => {
                        result?;
                        break;
                    }
                }
            }
        }
        Ok(())
    }
    pub async fn close_stdin(&mut self) -> Result<()> {
        self.input(JobInput::Eof).await
    }
    pub async fn send_signal(&mut self, number: i32) -> Result<()> {
        self.input(JobInput::Signal { number }).await
    }
    pub async fn resize(&mut self, window: Window) -> Result<()> {
        self.input(JobInput::Resize {
            rows: window.rows,
            cols: window.cols,
        })
        .await
    }
    pub async fn cancel(&mut self) -> Result<()> {
        self.input(JobInput::Cancel).await
    }

    async fn finish(&mut self, collect: bool) -> Result<Completed> {
        let mut stdout = Vec::new();
        let mut stderr = Vec::new();
        loop {
            let page = self.read().await?;
            if collect {
                if page.lost.is_some() {
                    return Err(Error::new("OutputGap", "output frames were evicted"));
                }
                for event in &page.events {
                    if stdout.len() + stderr.len() + event.data.len() > 64 << 20 {
                        return Err(Error::new(
                            "OutputLimit",
                            "aggregate job output exceeded 64 MiB",
                        ));
                    }
                    if event.channel == "stdout" {
                        stdout.extend(&event.data);
                    } else {
                        stderr.extend(&event.data);
                    }
                }
            }
            if page.done {
                if let Some(e) = page.status.error {
                    return Err(e);
                }
                return Ok(Completed {
                    code: page.status.code.ok_or_else(Error::unknown)?,
                    stdout,
                    stderr,
                });
            }
            if page.events.is_empty() {
                sleep(Duration::from_millis(30)).await;
            }
        }
    }
    pub async fn collect(&mut self) -> Result<Completed> {
        self.finish(true).await
    }
    pub async fn wait(&mut self) -> Result<i32> {
        Ok(self.finish(false).await?.code)
    }
}

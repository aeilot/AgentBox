use crate::protocol::*;
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::Value;
use std::{
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use tokio::{io::BufReader, net::UnixStream, time::timeout};

mod jobs;
pub use jobs::{Job, JobOptions, JobStatus, OutputFrame, OutputPage};
mod volume;
pub use volume::{Volume, VolumeCheckout, VolumeInfo};
mod workspace;
pub use workspace::{Workspace, WorkspaceInfo};

/// Metadata for one persistent object. The bytes stay on the host until fetched.
#[derive(Debug, Clone, PartialEq, Eq, serde::Deserialize)]
pub struct Artifact {
    pub key: String,
    pub bytes: u64,
}

#[derive(Clone)]
pub struct Client {
    socket: PathBuf,
    token: Arc<str>,
}

#[derive(Clone)]
pub struct Group {
    pub id: String,
    client: Client,
}

#[derive(Clone)]
pub struct Agent {
    pub id: String,
    pub name: String,
    pub batch_id: String,
    pub expires_ms: i64,
    pub shared: bool,
    group: Group,
}

#[derive(Clone)]
pub struct Session {
    pub agent: Agent,
    pub resumed: bool,
    pub idle_s: u32,
}

#[derive(Clone)]
pub struct ParkedSession {
    group: Group,
    pub batch_id: String,
    pub generation: String,
    pub retained_until_ms: i64,
}

impl ParkedSession {
    /// Request retirement only while this exact interval remains parked.
    pub async fn discard(&self, key: &str) -> Result<bool> {
        let command = SessionCommand::DiscardParked {
            group: self.group.id.clone(),
            batch: self.batch_id.clone(),
            generation: self.generation.clone(),
        };
        let (reply, _) = timeout(
            Duration::from_secs(30),
            self.group.client.begin(command, Some(key.into())),
        )
        .await
        .map_err(|_| Error::unknown())??;
        reply["retiring"].as_bool().ok_or_else(Error::unknown)
    }
}

impl Session {
    pub async fn park_with_receipt(&self, key: &str) -> Result<ParkedSession> {
        self.agent.group.client.require("park_receipts").await?;
        let reply = self.agent.park_request(key).await?;
        Ok(ParkedSession {
            group: self.agent.group.clone(),
            batch_id: self.agent.batch_id.clone(),
            generation: string(&reply, "generation")?,
            retained_until_ms: reply["retained_until_ms"]
                .as_i64()
                .ok_or_else(Error::unknown)?,
        })
    }
    pub async fn park(&self, key: &str) -> Result<i64> {
        self.agent.park(key).await
    }
}

pub struct Execution {
    input: ExecutionInput,
    output: ExecutionOutput,
}

/// Own this half in a separate task for full-duplex execution.
pub struct ExecutionInput {
    writer: tokio::net::unix::OwnedWriteHalf,
    closed: bool,
}

pub struct ExecutionOutput {
    reader: BufReader<tokio::net::unix::OwnedReadHalf>,
    decoder: Decoder,
}

#[derive(Debug)]
pub struct Completed {
    pub code: i32,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

fn string(value: &Value, key: &str) -> Result<String> {
    value[key]
        .as_str()
        .map(String::from)
        .ok_or_else(Error::unknown)
}

impl Client {
    pub fn new(socket: impl AsRef<Path>, token: impl Into<Arc<str>>) -> Self {
        Self {
            socket: socket.as_ref().into(),
            token: token.into(),
        }
    }
    pub fn from_env() -> Result<Self> {
        let socket = std::env::var_os("AGENTBOX_SOCKET")
            .ok_or_else(|| Error::invalid("missing AGENTBOX_SOCKET"))?;
        let token = std::env::var_os("AGENTBOX_TOKEN_FILE")
            .ok_or_else(|| Error::invalid("missing AGENTBOX_TOKEN_FILE"))?;
        let secret = std::fs::read_to_string(token).map_err(|_| Error::denied())?;
        Ok(Self::new(socket, secret.trim()))
    }

    pub async fn groups(&self) -> Result<Value> {
        self.request(Command::Groups, None).await
    }

    async fn begin(
        &self,
        command: impl serde::Serialize,
        key: Option<String>,
    ) -> Result<(Value, Execution)> {
        let (reader, mut writer) = UnixStream::connect(&self.socket)
            .await
            .map_err(|e| Error::new("Unavailable", e.to_string()))?
            .into_split();
        let mut io = BufReader::new(reader);
        send(
            &mut writer,
            &Request {
                v: VERSION,
                token: self.token.to_string(),
                id: key,
                command,
            },
        )
        .await?;
        let response = Decoder::default().receive::<Response>(&mut io).await?;
        Ok((
            response.result()?,
            Execution {
                input: ExecutionInput {
                    writer,
                    closed: false,
                },
                output: ExecutionOutput {
                    reader: io,
                    decoder: Decoder::default(),
                },
            },
        ))
    }
    pub async fn request(&self, command: Command, key: Option<String>) -> Result<Value> {
        timeout(Duration::from_secs(340), self.begin(command, key))
            .await
            .map_err(|_| Error::unknown())?
            .map(|(v, _)| v)
    }
    pub async fn info(&self) -> Result<Value> {
        self.request(Command::Info, None).await
    }
    async fn require(&self, capability: &str) -> Result<()> {
        if self.info().await?["capabilities"][capability].as_u64() != Some(1) {
            return Err(Error::new(
                "Unsupported",
                format!("host does not support {capability} version 1"),
            ));
        }
        Ok(())
    }
    pub async fn create(&self, name: &str, cpu: u32, memory_mib: u64, key: &str) -> Result<Group> {
        let v = self
            .request(
                Command::Create {
                    name: name.into(),
                    cpu,
                    memory_mib,
                },
                Some(key.into()),
            )
            .await?;
        Ok(Group {
            id: string(&v, "id")?,
            client: self.clone(),
        })
    }
    pub async fn open(&self, group: &str) -> Result<Group> {
        let v = self
            .request(
                Command::Open {
                    group: group.into(),
                },
                None,
            )
            .await?;
        Ok(Group {
            id: string(&v, "id")?,
            client: self.clone(),
        })
    }
}

impl Group {
    pub async fn stats(&self) -> Result<Value> {
        self.client
            .request(
                Command::Stats {
                    group: self.id.clone(),
                },
                None,
            )
            .await
    }
    pub async fn resize(
        &self,
        cpu: Option<u32>,
        memory_mib: Option<u64>,
        version: u64,
        key: &str,
    ) -> Result<Value> {
        self.client
            .request(
                Command::Resize {
                    group: self.id.clone(),
                    cpu,
                    memory_mib,
                    version,
                },
                Some(key.into()),
            )
            .await
    }
    /// Replace the idle Group's per-VM cgroup settings at an exact version.
    pub async fn configure_resources(
        &self,
        policy: ResourcePolicy,
        version: u64,
        key: &str,
    ) -> Result<Value> {
        policy.validate()?;
        self.client.require("resource_policy").await?;
        let command = ResourceCommand::ConfigureResources {
            group: self.id.clone(),
            version,
            policy,
        };
        self.resources(command, key).await
    }
    /// Retire parked sessions. Returned reservations remain charged until destruction.
    pub async fn reclaim_idle(&self, key: &str) -> Result<Value> {
        self.client.require("reclaim_idle").await?;
        self.resources(
            ResourceCommand::ReclaimIdle {
                group: self.id.clone(),
            },
            key,
        )
        .await
    }
    async fn resources(&self, command: ResourceCommand, key: &str) -> Result<Value> {
        timeout(
            Duration::from_secs(10),
            self.client.begin(command, Some(key.into())),
        )
        .await
        .map_err(|_| Error::unknown())?
        .map(|(value, _)| value)
    }
    pub async fn prewarm(&self, profile: Profile, count: u32, key: &str) -> Result<Value> {
        self.client
            .request(
                Command::Prewarm {
                    group: self.id.clone(),
                    profile,
                    count,
                },
                Some(key.into()),
            )
            .await
    }
    pub async fn spawn_many(
        &self,
        names: &[&str],
        profile: Profile,
        warm: Warm,
        lease_s: u32,
        timeout_s: u32,
        key: &str,
    ) -> Result<Vec<Agent>> {
        let result = self
            .client
            .request(
                Command::Spawn {
                    group: self.id.clone(),
                    names: names.iter().map(|s| s.to_string()).collect(),
                    profile,
                    warm,
                    lease_s,
                    timeout_s,
                },
                Some(key.into()),
            )
            .await?;
        self.handles(&result)
    }
    pub async fn spawn(
        &self,
        name: &str,
        profile: Profile,
        lease_s: u32,
        key: &str,
    ) -> Result<Agent> {
        self.spawn_many(&[name], profile, Warm::Prefer, lease_s, 60, key)
            .await?
            .pop()
            .ok_or_else(Error::unknown)
    }
    pub async fn open_session(
        &self,
        thread: &str,
        profile: Profile,
        lease_s: u32,
        idle_s: u32,
        require_existing: bool,
        key: &str,
    ) -> Result<Session> {
        self.client.require("retained_sessions").await?;
        let command = crate::protocol::SessionCommand::OpenSession {
            group: self.id.clone(),
            thread: thread.into(),
            profile,
            lease_s,
            idle_s,
            timeout_s: 60,
            require_existing,
        };
        let (result, _) = timeout(
            Duration::from_secs(90),
            self.client.begin(command, Some(key.into())),
        )
        .await
        .map_err(|_| Error::unknown())??;
        Ok(Session {
            agent: self.handles(&result)?.pop().ok_or_else(Error::unknown)?,
            resumed: result["resumed"].as_bool().ok_or_else(Error::unknown)?,
            idle_s: result["idle_s"]
                .as_u64()
                .and_then(|v| v.try_into().ok())
                .ok_or_else(Error::unknown)?,
        })
    }
    fn handles(&self, result: &Value) -> Result<Vec<Agent>> {
        result["agents"]
            .as_array()
            .ok_or_else(Error::unknown)?
            .iter()
            .map(|v| {
                Ok(Agent {
                    id: string(v, "id")?,
                    name: string(v, "name")?,
                    batch_id: string(v, "batch")?,
                    shared: v["sharing"] == "shared",
                    expires_ms: v["expires_ms"].as_i64().ok_or_else(Error::unknown)?,
                    group: self.clone(),
                })
            })
            .collect()
    }
    pub async fn agent(&self, agent_id: &str) -> Result<Agent> {
        self.agents()
            .await?
            .into_iter()
            .find(|a| a.id == agent_id)
            .ok_or_else(Error::stale)
    }
    pub async fn agents(&self) -> Result<Vec<Agent>> {
        self.handles(
            &self
                .client
                .request(
                    Command::Agents {
                        group: self.id.clone(),
                    },
                    None,
                )
                .await?,
        )
    }
    pub async fn wait_reclaimed(&self, batch: &str, timeout_s: u32) -> Result<Value> {
        self.client
            .request(
                Command::Reclaimed {
                    group: self.id.clone(),
                    batch: batch.into(),
                    timeout_s,
                },
                None,
            )
            .await
    }
    pub async fn delete(&self, force: bool, key: &str) -> Result<Value> {
        self.client
            .request(
                Command::Delete {
                    group: self.id.clone(),
                    force,
                },
                Some(key.into()),
            )
            .await
    }
    pub async fn put(&self, name: &str, data: &[u8], key: &str) -> Result<Value> {
        self.client
            .request(
                Command::Put {
                    group: self.id.clone(),
                    key: name.into(),
                    data: STANDARD.encode(data),
                },
                Some(key.into()),
            )
            .await
    }
    pub async fn get(&self, name: &str) -> Result<Vec<u8>> {
        let v = self
            .client
            .request(
                Command::Get {
                    group: self.id.clone(),
                    key: name.into(),
                },
                None,
            )
            .await?;
        STANDARD
            .decode(string(&v, "data")?)
            .map_err(|_| Error::unknown())
    }
    /// Return metadata ordered by key. No object contents are fetched.
    pub async fn artifacts(&self) -> Result<Vec<Artifact>> {
        let mut result = self
            .client
            .request(
                Command::Artifacts {
                    group: self.id.clone(),
                },
                None,
            )
            .await?;
        serde_json::from_value(result["artifacts"].take()).map_err(|_| Error::unknown())
    }
    /// Remove a key and report whether it existed when this request was committed.
    pub async fn remove(&self, name: &str, request_id: &str) -> Result<bool> {
        let result = self
            .client
            .request(
                Command::Remove {
                    group: self.id.clone(),
                    key: name.into(),
                },
                Some(request_id.into()),
            )
            .await?;
        result["removed"].as_bool().ok_or_else(Error::unknown)
    }
}

impl Agent {
    /// The operator's permitted guest-side aliases and port numbers.
    pub async fn network_info(&self) -> Result<Value> {
        self.group.client.require("network").await?;
        let command = NetworkCommand::NetworkInfo {
            group: self.group.id.clone(),
            agent: self.id.clone(),
        };
        let (reply, _) = timeout(
            Duration::from_secs(10),
            self.group.client.begin(command, None),
        )
        .await
        .map_err(|_| Error::unknown())??;
        Ok(reply)
    }

    /// Raw duplex stream, bound to this private lease. Preserve data that
    /// arrived in the same read as the acknowledgement.
    pub async fn open_port(
        &self,
        port: u16,
        key: &str,
    ) -> Result<(
        BufReader<tokio::net::unix::OwnedReadHalf>,
        tokio::net::unix::OwnedWriteHalf,
    )> {
        self.group.client.require("network").await?;
        let command = NetworkCommand::ConnectPort {
            group: self.group.id.clone(),
            agent: self.id.clone(),
            port,
        };
        let (_, io) = timeout(
            Duration::from_secs(12),
            self.group.client.begin(command, Some(key.into())),
        )
        .await
        .map_err(|_| Error::unknown())??;
        Ok((io.output.reader, io.input.writer))
    }

    pub async fn park(&self, key: &str) -> Result<i64> {
        self.group.client.require("retained_sessions").await?;
        self.park_request(key).await?["retained_until_ms"]
            .as_i64()
            .ok_or_else(Error::unknown)
    }

    async fn park_request(&self, key: &str) -> Result<Value> {
        let command = crate::protocol::SessionCommand::ParkSession {
            group: self.group.id.clone(),
            agent: self.id.clone(),
        };
        let (reply, _) = timeout(
            Duration::from_secs(30),
            self.group.client.begin(command, Some(key.into())),
        )
        .await
        .map_err(|_| Error::unknown())??;
        Ok(reply)
    }
    /// Read a validated guest tree without interpreting its names on the host.
    pub async fn export_tree(&self, source: &str, key: &str) -> Result<crate::FileTree> {
        let bytes = self.transfer("pack", source, None, key).await?;
        crate::FileTree::from_bytes(bytes)
    }

    /// Publish a validated file or directory in this lease with no overwrites.
    pub async fn import_tree(
        &self,
        destination: &str,
        data: &crate::FileTree,
        key: &str,
    ) -> Result<()> {
        self.transfer("put", destination, Some(data), key).await?;
        Ok(())
    }

    async fn transfer(
        &self,
        op: &str,
        path: &str,
        data: Option<&crate::FileTree>,
        key: &str,
    ) -> Result<Vec<u8>> {
        self.group.client.require("file_tree").await?;
        let mut argv = vec!["/usr/bin/python3", "-IBS", "/agentbox/tree.py", op, path];
        let digest = data.map(crate::FileTree::digest);
        if let Some(hash) = &digest {
            argv.push(hash);
        }
        let mut stream = self.exec(&argv, 60, key).await?;
        if let Some(tree) = data {
            stream.write(tree.as_bytes()).await?;
        }
        stream.close_stdin().await?;
        let output = stream.collect().await?;
        let code = match output.code {
            0 => return Ok(output.stdout),
            2 => "InvalidInput",
            3 => "Conflict",
            4 => "NotFound",
            5 => "StorageCapacityExceeded",
            6 => "FilePermissionDenied",
            _ => "OutcomeUnknown",
        };
        Err(Error::new(code, "file transfer failed"))
    }
    pub async fn stop(&self, key: &str) -> Result<Value> {
        self.group
            .client
            .request(
                Command::Stop {
                    group: self.group.id.clone(),
                    agent: self.id.clone(),
                },
                Some(key.into()),
            )
            .await
    }
    pub async fn exec(&self, argv: &[&str], timeout_s: u32, key: &str) -> Result<Execution> {
        self.exec_with(argv, timeout_s, key, ExecOptions::default())
            .await
    }

    /// Apply a working directory and environment to one invocation only.
    /// Empty options keep the original API v1 frame and request fingerprint.
    pub async fn exec_with(
        &self,
        argv: &[&str],
        timeout_s: u32,
        key: &str,
        context: ExecOptions,
    ) -> Result<Execution> {
        let argv = argv.iter().map(|s| s.to_string()).collect();
        let client = &self.group.client;
        let group = self.group.id.clone();
        let agent = self.id.clone();
        let key = Some(key.into());
        let (_, io) = timeout(Duration::from_secs(30), async {
            if context.is_empty() {
                client
                    .begin(
                        Command::Exec {
                            group,
                            agent,
                            argv,
                            timeout_s,
                        },
                        key,
                    )
                    .await
            } else {
                client.require("exec_context").await?;
                client
                    .begin(
                        ExtendedCommand::Exec {
                            group,
                            agent,
                            argv,
                            timeout_s,
                            context,
                        },
                        key,
                    )
                    .await
            }
        })
        .await
        .map_err(|_| Error::unknown())??;
        Ok(io)
    }
}

impl Execution {
    /// Feed binary stdin while draining both output streams. If the program
    /// exits early, prefer the terminal event over a concurrent write failure.
    pub async fn communicate(self, stdin: &[u8]) -> Result<Completed> {
        let (mut sender, receiver) = self.split();
        let output = receiver.collect();
        tokio::pin!(output);
        tokio::select! {
            result = &mut output => result,
            sent = async {
                sender.write(stdin).await?;
                sender.close_stdin().await
            } => match sent {
                Ok(()) => output.await,
                Err(error) => timeout(Duration::from_secs(1), output).await.unwrap_or(Err(error)),
            }
        }
    }

    pub fn split(self) -> (ExecutionInput, ExecutionOutput) {
        (self.input, self.output)
    }
    pub async fn write(&mut self, bytes: &[u8]) -> Result<()> {
        self.input.write(bytes).await
    }
    pub async fn close_stdin(&mut self) -> Result<()> {
        self.input.close_stdin().await
    }
    pub async fn cancel(&mut self) -> Result<()> {
        self.input.cancel().await
    }
    pub async fn wait(&mut self) -> Result<i32> {
        self.output.wait().await
    }
    pub async fn next_event(&mut self) -> Result<Event> {
        self.output.next_event().await
    }
    pub async fn collect(self) -> Result<Completed> {
        self.output.collect().await
    }
}

impl ExecutionInput {
    pub async fn write(&mut self, bytes: &[u8]) -> Result<()> {
        if self.closed {
            return Err(Error::invalid("stdin is closed"));
        }
        for chunk in bytes.chunks(MAX_CHUNK) {
            send(
                &mut self.writer,
                &Input::Stdin {
                    data: STANDARD.encode(chunk),
                },
            )
            .await?;
        }
        Ok(())
    }
    pub async fn close_stdin(&mut self) -> Result<()> {
        if !self.closed {
            send(&mut self.writer, &Input::Eof).await?;
            self.closed = true;
        }
        Ok(())
    }
    pub async fn cancel(&mut self) -> Result<()> {
        send(&mut self.writer, &Input::Cancel).await
    }
}

impl ExecutionOutput {
    pub async fn collect(mut self) -> Result<Completed> {
        let (mut stdout, mut stderr) = (vec![], vec![]);
        loop {
            let (data, is_stdout) = match self.next_event().await? {
                Event::Exit { code } => {
                    return Ok(Completed {
                        code,
                        stdout,
                        stderr,
                    });
                }
                Event::Failed { error } => return Err(error),
                Event::Stdout { data } => (data, true),
                Event::Stderr { data } => (data, false),
            };
            let bytes = STANDARD.decode(data).map_err(|_| Error::unknown())?;
            if bytes.len() > MAX_CHUNK
                || stdout.len() + stderr.len() + bytes.len() > 64 * 1024 * 1024
            {
                return Err(Error::new("OutputLimit", "command output too large"));
            }
            let stream = if is_stdout { &mut stdout } else { &mut stderr };
            stream.extend_from_slice(&bytes);
        }
    }
    pub async fn next_event(&mut self) -> Result<Event> {
        self.decoder.receive(&mut self.reader).await
    }
    pub async fn wait(&mut self) -> Result<i32> {
        loop {
            match self.next_event().await? {
                Event::Exit { code } => return Ok(code),
                Event::Failed { error } => return Err(error),
                _ => (),
            }
        }
    }
}

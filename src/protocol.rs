//! One request per connection. Exec keeps that connection for framed binary I/O.
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::Value;
use std::{collections::BTreeMap, fmt};
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncWrite, AsyncWriteExt};

pub const VERSION: u8 = 1;
pub const MAX_FRAME: usize = 256 * 1024;
pub const MAX_CHUNK: usize = 16384;
pub const MAX_ARTIFACT: usize = 128 * 1024;
pub const MAX_COMMAND: usize = 64 * 1024;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Error {
    pub code: String,
    pub message: String,
}

pub type Result<T> = std::result::Result<T, Error>;

impl Error {
    pub fn new(code: &str, msg: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            message: msg.into(),
        }
    }
    pub fn invalid(msg: impl Into<String>) -> Self {
        Self::new("InvalidInput", msg)
    }
    pub fn internal() -> Self {
        Self::new("Internal", "internal operation failed")
    }
    pub fn unknown() -> Self {
        Self::new(
            "OutcomeUnknown",
            "request outcome unavailable, reconcile before retrying",
        )
    }
    pub fn stale() -> Self {
        Self::new("StaleLease", "lease is no longer active")
    }
    pub fn denied() -> Self {
        Self::new("PermissionDenied", "access denied")
    }
    pub fn not_found() -> Self {
        Self::new("NotFound", "resource not found")
    }
    pub fn capacity() -> Self {
        Self::new("CapacityExceeded", "resource limit exceeded")
    }
    pub fn conflict(msg: impl Into<String>) -> Self {
        Self::new("Conflict", msg)
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}
impl std::error::Error for Error {}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq, Default)]
#[serde(rename_all = "snake_case")]
pub enum Reuse {
    #[default]
    None,
    /// A warm inventory slot that has never been leased. Destroy it after use.
    Fresh,
    /// Accept the operator-selected global policy, including snapshot reuse.
    Global,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq, Default)]
#[serde(rename_all = "snake_case")]
pub enum Warm {
    #[default]
    Prefer,
    Required,
}

#[derive(Serialize, Deserialize, Clone, Debug)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    pub image: String,
    pub isolation: String,
    pub sharing: String,
    pub network: String,
    pub vcpus: u32,
    pub guest_memory_mib: u32,
    #[serde(default)]
    pub reuse: Reuse,
}

impl Profile {
    /// A private offline runc task inside a microVM with an approved tool image.
    pub fn container(image: impl Into<String>) -> Self {
        Self {
            isolation: "container".into(),
            guest_memory_mib: 1024,
            ..Self::microvm(image)
        }
    }

    /// A private offline gVisor task inside a microVM with an approved tool image.
    pub fn gvisor(image: impl Into<String>) -> Self {
        Self {
            isolation: "gvisor".into(),
            ..Self::container(image)
        }
    }

    /// Join the Group's private microVM under the original credential.
    pub fn shared(image: impl Into<String>) -> Self {
        Self {
            sharing: "shared".into(),
            ..Self::microvm(image)
        }
    }

    pub fn microvm(image: impl Into<String>) -> Self {
        Self {
            image: image.into(),
            isolation: "microvm".into(),
            sharing: "exclusive".into(),
            network: "none".into(),
            vcpus: 1,
            guest_memory_mib: 512,
            reuse: Reuse::None,
        }
    }
}

/// Per-VM cgroup settings attached to a Group. The CPU burst allowance
/// scales with vCPUs and low memory protection scales with slot size.
#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ResourcePolicy {
    pub cpu_weight: u32,
    pub cpu_burst_us_per_vcpu: u32,
    pub memory_low_percent: u32,
}

impl Default for ResourcePolicy {
    fn default() -> Self {
        Self {
            cpu_weight: 100,
            cpu_burst_us_per_vcpu: 0,
            memory_low_percent: 0,
        }
    }
}

impl ResourcePolicy {
    pub fn validate(self) -> Result<()> {
        if !(1..=10_000).contains(&self.cpu_weight)
            || self.cpu_burst_us_per_vcpu > 100_000
            || self.memory_low_percent > 100
        {
            return Err(Error::invalid("resource policy outside limits"));
        }
        Ok(())
    }
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum ResourceCommand {
    ConfigureResources {
        group: String,
        version: u64,
        policy: ResourcePolicy,
    },
    ReclaimIdle {
        group: String,
    },
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request<C = Command> {
    pub v: u8,
    pub token: String,
    pub id: Option<String>,
    pub command: C,
}

/// One invocation only. No environment from the SDK process is copied.
/// Deliberately does not implement Debug, to keep values out of diagnostics.
#[derive(Serialize, Deserialize, Clone, Default, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ExecOptions {
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "directory"
    )]
    pub cwd: Option<String>,
    #[serde(
        default,
        skip_serializing_if = "BTreeMap::is_empty",
        deserialize_with = "environment"
    )]
    pub env: BTreeMap<String, String>,
}

impl ExecOptions {
    pub fn is_empty(&self) -> bool {
        self.cwd.is_none() && self.env.is_empty()
    }
}

// Explicit null and duplicate names must not silently revert to a default.
fn directory<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<String>, D::Error> {
    String::deserialize(d).map(Some)
}

fn environment<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> std::result::Result<BTreeMap<String, String>, D::Error> {
    struct Entries;
    impl<'de> serde::de::Visitor<'de> for Entries {
        type Value = BTreeMap<String, String>;
        fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.write_str("distinct environment entries")
        }
        fn visit_map<M: serde::de::MapAccess<'de>>(
            self,
            mut map: M,
        ) -> std::result::Result<Self::Value, M::Error> {
            let mut values = BTreeMap::new();
            while let Some((key, value)) = map.next_entry()? {
                if values.insert(key, value).is_some() {
                    return Err(serde::de::Error::custom("duplicate environment name"));
                }
            }
            Ok(values)
        }
    }
    d.deserialize_map(Entries)
}

/// Additive API v1 operations. Keep `Command` construction and exhaustive
/// matches source-compatible for applications using the original Rust API.
#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum ExtendedCommand {
    Exec {
        group: String,
        agent: String,
        argv: Vec<String>,
        timeout_s: u32,
        context: ExecOptions,
    },
}

/// Transfer published Group files without binding a Sandbox. Import uses
/// one bounded binary body after an explicit "ready" acknowledgement.
#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum ArchiveCommand {
    ImportWorkspace {
        group: String,
        version: u64,
        bytes: usize,
        sha256: String,
    },
    CloneWorkspace {
        group: String,
        source: String,
        source_version: u64,
        sha256: String,
    },
}

/// Port forwarding switches to a raw byte stream after a successful reply.
#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum NetworkCommand {
    NetworkInfo {
        group: String,
        agent: String,
    },
    ConnectPort {
        group: String,
        agent: String,
        port: u16,
    },
}

/// Private, principal-scoped VM retention. The original lease deadline never moves.
#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum SessionCommand {
    OpenSession {
        group: String,
        thread: String,
        profile: Profile,
        lease_s: u32,
        idle_s: u32,
        timeout_s: u32,
        require_existing: bool,
    },
    DiscardParked {
        group: String,
        batch: String,
        generation: String,
    },
    ParkSession {
        group: String,
        agent: String,
    },
}

/// Jobs are opt-in. Read cursors are event indices in a bounded, per-lease journal.
#[derive(Serialize, Deserialize, Clone, Copy, Debug)]
#[serde(deny_unknown_fields)]
pub struct Window {
    pub rows: u16,
    pub cols: u16,
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum JobCommand {
    Job {
        group: String,
        agent: String,
        action: JobAction,
    },
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum JobAction {
    Start {
        argv: Vec<String>,
        #[serde(default)]
        context: ExecOptions,
        timeout_s: u32,
        terminal: Option<Window>,
        service: bool,
    },
    List,
    Read {
        execution: String,
        cursor: u64,
    },
    Claim {
        execution: String,
    },
    Input {
        execution: String,
        writer: String,
        sequence: u64,
        input: JobInput,
    },
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum JobInput {
    Stdin { data: String },
    Eof,
    Cancel,
    Signal { number: i32 },
    Resize { rows: u16, cols: u16 },
}

/// Additional Group operations share request identity with v1 Group mutations.
#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum VolumeCommand {
    Volume { group: String, action: VolumeAction },
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum VolumeAction {
    List,
    Info {
        volume: String,
    },
    Create {
        name: String,
    },
    Fork {
        volume: String,
        version: u64,
        name: String,
        sealed: bool,
    },
    Delete {
        volume: String,
        version: u64,
    },
    Read {
        volume: String,
        version: u64,
        offset: usize,
    },
    Publish {
        volume: String,
        version: u64,
        bytes: usize,
        sha256: String,
        agent: Option<String>,
    },
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum GroupCommand {
    Workspace {
        group: String,
        action: WorkspaceAction,
    },
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum WorkspaceAction {
    Info,
    Check {
        writer: String,
    },
    Read {
        version: u64,
        offset: u64,
    },
    Acquire {
        agent: String,
    },
    Release {
        writer: String,
    },
    Begin {
        writer: String,
        version: u64,
        bytes: u64,
        sha256: String,
    },
    Append {
        writer: String,
        upload: String,
        offset: u64,
        data: String,
    },
    Commit {
        writer: String,
        upload: String,
    },
    Abort {
        writer: String,
        upload: String,
    },
    Clear {
        version: u64,
    },
}

#[derive(Serialize, Deserialize, Clone)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Command {
    Info,
    Create {
        name: String,
        cpu: u32,
        memory_mib: u64,
    },
    Open {
        group: String,
    },
    Groups,
    Stats {
        group: String,
    },
    Agents {
        group: String,
    },
    Resize {
        group: String,
        version: u64,
        cpu: Option<u32>,
        memory_mib: Option<u64>,
    },
    Delete {
        group: String,
        #[serde(default)]
        force: bool,
    },
    Prewarm {
        group: String,
        profile: Profile,
        count: u32,
    },
    Spawn {
        group: String,
        profile: Profile,
        names: Vec<String>,
        warm: Warm,
        lease_s: u32,
        timeout_s: u32,
    },
    Stop {
        group: String,
        agent: String,
    },
    Reclaimed {
        group: String,
        batch: String,
        timeout_s: u32,
    },
    Exec {
        group: String,
        agent: String,
        argv: Vec<String>,
        timeout_s: u32,
    },
    Put {
        group: String,
        key: String,
        data: String,
    },
    Get {
        group: String,
        key: String,
    },
    Artifacts {
        group: String,
    },
    Remove {
        group: String,
        key: String,
    },
}

impl Command {
    pub fn readonly(&self) -> bool {
        matches!(
            self,
            Self::Info
                | Self::Groups
                | Self::Open { .. }
                | Self::Stats { .. }
                | Self::Agents { .. }
                | Self::Reclaimed { .. }
                | Self::Get { .. }
                | Self::Artifacts { .. }
        )
    }
    pub fn scope(&self) -> &str {
        match self {
            Self::Create { .. } | Self::Groups | Self::Info => "",
            Self::Delete { group, .. }
            | Self::Resize { group, .. }
            | Self::Prewarm { group, .. }
            | Self::Spawn { group, .. }
            | Self::Open { group }
            | Self::Stats { group }
            | Self::Agents { group }
            | Self::Reclaimed { group, .. }
            | Self::Get { group, .. }
            | Self::Artifacts { group }
            | Self::Remove { group, .. }
            | Self::Put { group, .. } => group,
            Self::Stop { agent, .. } | Self::Exec { agent, .. } => agent,
        }
    }
}

#[derive(Serialize, Deserialize, Clone, Debug)]
#[serde(rename_all = "snake_case")]
pub enum Response {
    Ok(Value),
    Error(Error),
}

impl Response {
    pub fn result(self) -> Result<Value> {
        match self {
            Self::Ok(value) => Ok(value),
            Self::Error(error) => Err(error),
        }
    }
}

impl From<Result<Value>> for Response {
    fn from(result: Result<Value>) -> Self {
        match result {
            Ok(value) => Self::Ok(value),
            Err(error) => Self::Error(error),
        }
    }
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Input {
    Stdin { data: String },
    Eof,
    Cancel,
}

#[derive(Serialize, Deserialize, Debug)]
#[serde(tag = "event", rename_all = "snake_case", deny_unknown_fields)]
pub enum Event {
    Stdout { data: String },
    Stderr { data: String },
    Exit { code: i32 },
    Failed { error: Error },
}

/// The buffer lives outside the future so cancellation in select! preserves partial frames.
#[derive(Default)]
pub struct Decoder {
    partial: Vec<u8>,
}

impl Decoder {
    /// Partial input cannot be carried across lease boundaries.
    pub fn is_empty(&self) -> bool {
        self.partial.is_empty()
    }
    pub async fn receive<T: DeserializeOwned>(
        &mut self,
        reader: &mut (impl AsyncBufRead + Unpin),
    ) -> Result<T> {
        loop {
            let buf = reader.fill_buf().await.map_err(|_| Error::unknown())?;
            if buf.is_empty() {
                return Err(Error::unknown());
            }
            let end = buf.iter().position(|&c| c == b'\n');
            let n = end.unwrap_or(buf.len());
            if self.partial.len() + n > MAX_FRAME {
                return Err(Error::invalid("frame too large"));
            }
            self.partial.extend_from_slice(&buf[..n]);
            reader.consume(n + usize::from(end.is_some()));
            if end.is_some() {
                let value = serde_json::from_slice(&self.partial)
                    .map_err(|_| Error::invalid("invalid protocol frame"));
                self.partial.clear();
                return value;
            }
        }
    }
}
pub async fn send<W: AsyncWrite + Unpin, T: Serialize>(writer: &mut W, message: &T) -> Result<()> {
    let mut frame = serde_json::to_vec(message).map_err(|_| Error::internal())?;
    if frame.len() > MAX_FRAME {
        return Err(Error::invalid("frame too large"));
    }
    frame.push(b'\n');
    writer.write_all(&frame).await.map_err(|_| Error::unknown())
}

pub fn id() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{BufReader, duplex};
    #[tokio::test]
    async fn bounded_and_cancellation_safe() {
        let (mut tx, rx) = duplex(256);
        let mut reader = BufReader::new(rx);
        let mut decoder = Decoder::default();
        tx.write_all(b"{\"v\":").await.unwrap();
        assert!(
            tokio::time::timeout(
                std::time::Duration::from_millis(10),
                decoder.receive::<Value>(&mut reader)
            )
            .await
            .is_err()
        );
        tx.write_all(b"1}\n2\n").await.unwrap();
        assert_eq!(decoder.receive::<Value>(&mut reader).await.unwrap()["v"], 1);
        assert_eq!(decoder.receive::<i32>(&mut reader).await.unwrap(), 2);
        let data = vec![b'x'; MAX_FRAME + 1];
        assert_eq!(
            decoder
                .receive::<Value>(&mut data.as_slice())
                .await
                .unwrap_err()
                .code,
            "InvalidInput"
        );
    }
    #[test]
    fn no_unknown_fields() {
        assert!(
            serde_json::from_str::<Command>(
                r#"{"op":"exec","group":"g","agent":"a","argv":["id"],"timeout_s":10,"host":true}"#
            )
            .is_err()
        );
    }
    #[test]
    fn execution_options_are_strict_and_canonical() {
        for bad in [
            r#"{"env":{"COLOR":"red","COLOR":"blue"}}"#,
            r#"{"env":{"COLOR":null}}"#,
            r#"{"cwd":null}"#,
            r#"{"uid":0}"#,
        ] {
            assert!(serde_json::from_str::<ExecOptions>(bad).is_err());
        }
        let opts: ExecOptions = serde_json::from_str(r#"{"env":{"Z":"1","A":"2"}}"#).unwrap();
        assert_eq!(
            serde_json::to_string(&opts).unwrap(),
            r#"{"env":{"A":"2","Z":"1"}}"#
        );
    }
}

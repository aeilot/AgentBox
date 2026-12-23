//! AgentBox client and versioned Unix-domain protocol.
pub mod client;
pub mod protocol;
pub use client::{
    Agent, Artifact, Client, Completed, Execution, ExecutionInput, ExecutionOutput, Group,
};
pub use protocol::{Error, Profile, Result, Reuse, Warm, id as request_id};

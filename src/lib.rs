//! AgentBox client and versioned Unix-domain protocol.
pub mod client;
#[cfg(feature = "c-api")]
mod ffi;
pub mod protocol;
pub mod tree;
pub use client::{
    Agent, Artifact, Client, Completed, Execution, ExecutionInput, ExecutionOutput, Group, Job,
    JobOptions, JobStatus, OutputFrame, OutputPage, ParkedSession, Session, Volume, VolumeCheckout,
    VolumeInfo, Workspace, WorkspaceInfo,
};
pub use protocol::{
    Error, ExecOptions, Profile, ResourcePolicy, Result, Reuse, Warm, Window, id as request_id,
};
pub use tree::FileTree;

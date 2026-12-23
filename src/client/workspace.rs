//! Explicit checkout and save. Dropping a handle cannot perform async I/O.
//! Stop the Agent or release the writer to close it before the lease deadline.
use super::*;
use crate::FileTree;
use WorkspaceAction as Action;
use sha2::{Digest, Sha256};

pub const PROJECT: &str = "/workspace/project";

#[derive(Clone, Debug, serde::Deserialize)]
pub struct WorkspaceInfo {
    pub version: u64,
    pub busy: bool,
    pub bytes: usize,
    pub staged_bytes: usize,
    pub uploaded_bytes: usize,
    pub sha256: Option<String>,
}

fn metadata(value: Value) -> Result<WorkspaceInfo> {
    serde_json::from_value(value).map_err(|_| Error::unknown())
}

pub struct Workspace {
    agent: Agent,
    writer: String,
    current: WorkspaceInfo,
}

impl Group {
    async fn project(&self, action: Action, key: &str) -> Result<Value> {
        let request = GroupCommand::Workspace {
            group: self.id.clone(),
            action,
        };
        timeout(
            Duration::from_secs(30),
            self.client.begin(request, Some(key.to_string())),
        )
        .await
        .map_err(|_| Error::unknown())?
        .map(|(v, _)| v)
    }

    pub async fn workspace_info(&self) -> Result<WorkspaceInfo> {
        self.client.require("workspace").await?;
        metadata(self.project(Action::Info, &id()).await?)
    }

    pub async fn clear_workspace(&self, version: u64, key: &str) -> Result<WorkspaceInfo> {
        metadata(self.project(Action::Clear { version }, key).await?)
    }

    /// Import a whole directory to a Group at the specified destination version.
    /// Reuse the same key and digest after an ambiguous reply.
    pub async fn import_workspace(
        &self,
        tree: &FileTree,
        version: u64,
        key: &str,
    ) -> Result<WorkspaceInfo> {
        self.client.require("workspace_archive").await?;
        let request = ArchiveCommand::ImportWorkspace {
            group: self.id.clone(),
            version,
            bytes: tree.as_bytes().len(),
            sha256: tree.digest(),
        };
        metadata(self.upload_archive(tree, version, key, request).await?)
    }

    pub(super) async fn upload_archive(
        &self,
        tree: &FileTree,
        version: u64,
        key: &str,
        request: impl serde::Serialize,
    ) -> Result<Value> {
        use tokio::io::AsyncWriteExt;
        if tree.entries()?[0].kind != crate::tree::Kind::Directory || version >= i64::MAX as u64 {
            return Err(Error::invalid(
                "expected a directory and a valid destination version",
            ));
        }
        let bytes = tree.as_bytes().len();
        timeout(Duration::from_secs(40), async {
            let (mut reply, mut io) = self.client.begin(request, Some(key.into())).await?;
            if reply["ready"].as_u64() == Some(bytes as u64) {
                io.input
                    .writer
                    .write_all(tree.as_bytes())
                    .await
                    .map_err(|_| Error::unknown())?;
                io.input
                    .writer
                    .shutdown()
                    .await
                    .map_err(|_| Error::unknown())?;
                reply = io
                    .output
                    .decoder
                    .receive::<Response>(&mut io.output.reader)
                    .await?
                    .result()?;
            }
            if reply["version"].as_u64() != Some(version + 1)
                || reply["bytes"].as_u64() != Some(bytes as u64)
                || reply["sha256"].as_str() != Some(&tree.digest())
            {
                return Err(Error::unknown());
            }
            Ok(reply)
        })
        .await
        .map_err(|_| Error::unknown())?
    }

    /// Copy a pinned directory into a second empty Group under the same principal.
    pub async fn clone_workspace(
        &self,
        destination: &str,
        info: &WorkspaceInfo,
        key: &str,
    ) -> Result<WorkspaceInfo> {
        self.client.require("workspace_archive").await?;
        let request = ArchiveCommand::CloneWorkspace {
            group: destination.into(),
            source: self.id.clone(),
            source_version: info.version,
            sha256: info.sha256.clone().ok_or_else(Error::not_found)?,
        };
        let (value, _) = timeout(
            Duration::from_secs(30),
            self.client.begin(request, Some(key.into())),
        )
        .await
        .map_err(|_| Error::unknown())??;
        metadata(value)
    }

    /// Export exactly one version, failing on a concurrent publication.
    pub async fn export_workspace(&self, info: &WorkspaceInfo) -> Result<FileTree> {
        self.fetch_archive(info.bytes, info.version, info.sha256.as_deref(), None)
            .await
    }

    pub(super) async fn fetch_archive(
        &self,
        size: usize,
        version: u64,
        sha256: Option<&str>,
        volume: Option<&str>,
    ) -> Result<FileTree> {
        if size == 0 {
            return Err(Error::not_found());
        }
        if size > crate::tree::MAX_TREE {
            return Err(Error::invalid("invalid archive size"));
        }
        let mut bytes = Vec::with_capacity(size);
        while bytes.len() < size {
            let offset = bytes.len();
            let part = if let Some(volume) = volume {
                self.volume_command(
                    VolumeAction::Read {
                        volume: volume.into(),
                        version,
                        offset,
                    },
                    &id(),
                )
                .await?
            } else {
                self.project(
                    Action::Read {
                        version,
                        offset: offset as u64,
                    },
                    &id(),
                )
                .await?
            };
            let block = STANDARD
                .decode(string(&part, "data")?)
                .map_err(|_| Error::unknown())?;
            if block.len() != (size - offset).min(MAX_ARTIFACT) {
                return Err(Error::unknown());
            }
            bytes.extend(block);
        }
        let tree = FileTree::from_bytes(bytes)?;
        if sha256 != Some(&tree.digest()) {
            return Err(Error::unknown());
        }
        Ok(tree)
    }
}

impl Agent {
    /// Check out the Group project in a fresh lease. Only one writer can hold it.
    pub async fn checkout(&self, key: &str) -> Result<Workspace> {
        self.group.client.require("workspace").await?;
        let lease = self
            .group
            .project(
                Action::Acquire {
                    agent: self.id.clone(),
                },
                key,
            )
            .await?;
        let project = Workspace {
            agent: self.clone(),
            writer: string(&lease, "writer")?,
            current: metadata(lease["workspace"].clone())?,
        };
        if let Err(e) = project.populate().await {
            let _ = project.release(&id()).await;
            return Err(e);
        }
        Ok(project)
    }
}

impl Workspace {
    async fn populate(&self) -> Result<()> {
        if self.current.bytes == 0 {
            let result = self
                .agent
                .exec(&["mkdir", PROJECT], 15, &id())
                .await?
                .collect()
                .await?;
            if result.code != 0 {
                return Err(Error::conflict("checkout directory is unavailable"));
            }
        } else {
            let tree = self.agent.group.export_workspace(&self.current).await?;
            self.agent
                .transfer("checkout", PROJECT, Some(&tree), &id())
                .await?;
        }
        Ok(())
    }

    pub fn info(&self) -> &WorkspaceInfo {
        &self.current
    }

    pub async fn exec(&self, argv: &[&str], timeout_s: u32, key: &str) -> Result<Execution> {
        self.agent
            .exec_with(
                argv,
                timeout_s,
                key,
                ExecOptions {
                    cwd: Some(PROJECT.into()),
                    ..Default::default()
                },
            )
            .await
    }

    /// Save the complete tree. Use a stable request key through an ambiguous result.
    pub async fn save(&mut self, key: &str) -> Result<&WorkspaceInfo> {
        let group = &self.agent.group;
        let tree = self.agent.export_tree(PROJECT, &id()).await?;
        let digest = tree.digest();
        let writer = self.writer.clone();
        if self.current.sha256.as_ref() == Some(&digest) {
            let checked = metadata(group.project(Action::Check { writer }, &id()).await?)?;
            if checked.version != self.current.version {
                return Err(Error::conflict("workspace version changed"));
            }
            return Ok(&self.current);
        }
        let prefix = format!("save/{}", hex::encode(Sha256::digest(key.as_bytes())));
        let staging = group
            .project(
                Action::Begin {
                    writer: writer.clone(),
                    version: self.current.version,
                    bytes: tree.as_bytes().len() as u64,
                    sha256: digest,
                },
                &format!("{prefix}/start"),
            )
            .await?;
        let upload = string(&staging, "upload")?;
        let result = async {
            for (i, chunk) in tree.as_bytes().chunks(MAX_ARTIFACT).enumerate() {
                let offset = (i * MAX_ARTIFACT) as u64;
                group
                    .project(
                        Action::Append {
                            writer: writer.clone(),
                            upload: upload.clone(),
                            offset,
                            data: STANDARD.encode(chunk),
                        },
                        &format!("{prefix}/{offset}"),
                    )
                    .await?;
            }
            metadata(
                group
                    .project(
                        Action::Commit {
                            writer: writer.clone(),
                            upload: upload.clone(),
                        },
                        key,
                    )
                    .await?,
            )
        }
        .await;
        match result {
            Ok(published) => self.current = published,
            Err(e) => {
                let _ = group.project(Action::Abort { writer, upload }, &id()).await;
                return Err(e);
            }
        }
        Ok(&self.current)
    }

    pub async fn release(self, key: &str) -> Result<()> {
        self.agent
            .group
            .project(
                Action::Release {
                    writer: self.writer,
                },
                key,
            )
            .await?;
        Ok(())
    }
}

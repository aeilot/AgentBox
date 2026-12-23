//! Named, versioned Group directories with optimistic, explicit publication.
use super::*;
use crate::{
    FileTree,
    tree::{Entry, Kind},
};
use VolumeAction as Action;

#[derive(Clone, Debug, PartialEq, Eq, serde::Deserialize)]
pub struct VolumeInfo {
    pub id: String,
    pub name: String,
    pub version: u64,
    pub bytes: usize,
    pub sha256: Option<String>,
    pub sealed: bool,
}

/// A pinned head. Retain a sealed fork when the bytes must outlive the next write.
#[derive(Clone)]
pub struct Volume {
    group: Group,
    head: VolumeInfo,
}

pub struct VolumeCheckout {
    volume: Volume,
    path: String,
    agent: Agent,
}

impl Group {
    pub(super) async fn volume_command(&self, action: Action, key: &str) -> Result<Value> {
        let request = VolumeCommand::Volume {
            group: self.id.clone(),
            action,
        };
        timeout(
            Duration::from_secs(30),
            self.client.begin(request, Some(key.into())),
        )
        .await
        .map_err(|_| Error::unknown())?
        .map(|(v, _)| v)
    }

    fn volume_handle(&self, value: Value) -> Result<Volume> {
        let head = serde_json::from_value(value).map_err(|_| Error::unknown())?;
        Ok(Volume {
            group: self.clone(),
            head,
        })
    }

    pub async fn volumes(&self) -> Result<Vec<Volume>> {
        self.client.require("volumes").await?;
        let reply = self.volume_command(Action::List, &id()).await?;
        reply["volumes"]
            .as_array()
            .ok_or_else(Error::unknown)?
            .iter()
            .map(|value| self.volume_handle(value.clone()))
            .collect()
    }

    pub async fn create_volume(&self, name: &str, key: &str) -> Result<Volume> {
        self.client.require("volumes").await?;
        self.volume_handle(
            self.volume_command(Action::Create { name: name.into() }, key)
                .await?,
        )
    }

    pub async fn open_volume(&self, volume: &str) -> Result<Volume> {
        self.client.require("volumes").await?;
        self.volume_handle(
            self.volume_command(
                Action::Info {
                    volume: volume.into(),
                },
                &id(),
            )
            .await?,
        )
    }
}

impl Volume {
    pub fn info(&self) -> &VolumeInfo {
        &self.head
    }

    pub async fn refresh(&self) -> Result<Volume> {
        self.group.open_volume(&self.head.id).await
    }

    pub async fn fork(&self, name: &str, sealed: bool, key: &str) -> Result<Volume> {
        let action = Action::Fork {
            volume: self.head.id.clone(),
            version: self.head.version,
            name: name.into(),
            sealed,
        };
        self.group
            .volume_handle(self.group.volume_command(action, key).await?)
    }

    pub async fn delete(&self, key: &str) -> Result<()> {
        self.group
            .volume_command(
                Action::Delete {
                    volume: self.head.id.clone(),
                    version: self.head.version,
                },
                key,
            )
            .await?;
        Ok(())
    }

    pub async fn download(&self) -> Result<FileTree> {
        self.group
            .fetch_archive(
                self.head.bytes,
                self.head.version,
                self.head.sha256.as_deref(),
                Some(&self.head.id),
            )
            .await
    }

    pub async fn publish(&self, tree: &FileTree, key: &str) -> Result<Volume> {
        self.publish_from(tree, None, key).await
    }

    async fn publish_from(
        &self,
        tree: &FileTree,
        agent: Option<String>,
        key: &str,
    ) -> Result<Volume> {
        let version = self.head.version;
        let action = Action::Publish {
            volume: self.head.id.clone(),
            version,
            bytes: tree.as_bytes().len(),
            sha256: tree.digest(),
            agent,
        };
        let command = VolumeCommand::Volume {
            group: self.group.id.clone(),
            action,
        };
        let reply = self
            .group
            .upload_archive(tree, version, key, command)
            .await?;
        let updated = self.group.volume_handle(reply)?;
        if updated.head.id != self.head.id || updated.head.sealed {
            return Err(Error::unknown());
        }
        Ok(updated)
    }

    /// Materialize a copy at a fresh guest path. A checkout does not lock the volume.
    pub async fn checkout(&self, agent: &Agent, path: &str, key: &str) -> Result<VolumeCheckout> {
        if self.group.id != agent.group.id
            || self.group.client.socket != agent.group.client.socket
            || !Arc::ptr_eq(&self.group.client.token, &agent.group.client.token)
        {
            return Err(Error::invalid(
                "expected an Agent from this Group and client",
            ));
        }
        if agent.shared {
            return Err(Error::new(
                "IsolationUnavailable",
                "volume checkout requires exclusive use",
            ));
        }
        let tree = if self.head.bytes > 0 {
            self.download().await?
        } else {
            if self.refresh().await?.head != self.head {
                return Err(Error::conflict("volume version changed"));
            }
            FileTree::from_entries([Entry {
                path: "project",
                kind: Kind::Directory,
                data: &[],
            }])?
        };
        agent.transfer("checkout", path, Some(&tree), key).await?;
        Ok(VolumeCheckout {
            volume: self.clone(),
            path: path.into(),
            agent: agent.clone(),
        })
    }
}

impl VolumeCheckout {
    pub fn volume(&self) -> &Volume {
        &self.volume
    }

    pub async fn exec(&self, argv: &[&str], timeout_s: u32, key: &str) -> Result<Execution> {
        self.agent
            .exec_with(
                argv,
                timeout_s,
                key,
                ExecOptions {
                    cwd: Some(self.path.clone()),
                    ..Default::default()
                },
            )
            .await
    }

    pub async fn save(&mut self, key: &str) -> Result<&Volume> {
        if self.volume.head.sealed {
            return Err(Error::conflict("volume is sealed"));
        }
        let data = self.agent.export_tree(&self.path, &id()).await?;
        self.volume = self
            .volume
            .publish_from(&data, Some(self.agent.id.clone()), key)
            .await?;
        Ok(&self.volume)
    }
}

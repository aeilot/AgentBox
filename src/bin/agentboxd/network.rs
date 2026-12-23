//! Operator-owned network policy. Tenants name a profile and a guest port.
//! Host addresses, bearer credentials and socket paths never enter the VM.
use crate::{
    config::{Identity, credential_id},
    runtime::Runtime,
    shim::{self, Control},
    store::{self, Key},
    validate,
};
use agentbox::protocol::{Error, NetworkCommand, Response};
use anyhow::{Result, ensure};
use nix::unistd::Uid;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    fs,
    os::unix::fs::{FileTypeExt, MetadataExt},
    path::{Path, PathBuf},
    time::Duration,
};
use tokio::{net::UnixStream, time::timeout};

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Network {
    pub name: String,
    #[serde(default)]
    pub egress: Vec<Route>,
    #[serde(default)]
    pub ingress: Vec<u16>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Route {
    host: String,
    pub port: u16,
    socket: PathBuf,
}

pub fn name(value: &str) -> Result<()> {
    validate::label(value)?;
    ensure!(value.len() <= 64 && value != "none", "invalid network name");
    Ok(())
}

fn hostname(host: &str) -> bool {
    host.len() <= 128
        && host != "localhost"
        && host.bytes().any(|c| c.is_ascii_lowercase())
        && host.split('.').all(|s| {
            (1..=63).contains(&s.len())
                && !s.starts_with('-')
                && !s.ends_with('-')
                && s.bytes()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-')
        })
}

impl Network {
    pub fn validate(&self, state: &Path, daemon: &Path) -> Result<()> {
        name(&self.name)?;
        ensure!(
            (1..=16).contains(&(self.egress.len() + self.ingress.len())),
            "expected 1 to 16 routes"
        );
        let mut ports = HashSet::new();
        for &port in self
            .ingress
            .iter()
            .chain(self.egress.iter().map(|r| &r.port))
        {
            ensure!(
                port >= 1024 && ports.insert(port),
                "expected distinct unprivileged guest ports"
            );
        }
        for route in &self.egress {
            ensure!(hostname(&route.host), "invalid network alias");
            let path = &route.socket;
            ensure!(
                path.is_absolute()
                    && path.as_os_str().len() < 104
                    && path.file_name().is_some()
                    && path != daemon
                    && !path.starts_with(state),
                "invalid network endpoint"
            );
            route.check_parent()?;
        }
        Ok(())
    }

    pub fn public(&self) -> Value {
        let aliases: Vec<_> = self
            .egress
            .iter()
            .map(|r| json!({"port":r.port,"host":r.host}))
            .collect();
        json!({"name":self.name,"egress":aliases,"ingress":self.ingress})
    }
}

impl Route {
    fn check_parent(&self) -> Result<()> {
        let parent = self
            .socket
            .parent()
            .ok_or_else(|| Error::invalid("missing directory"))?;
        let meta = fs::symlink_metadata(parent)?;
        ensure!(
            parent.canonicalize()? == parent
                && meta.is_dir()
                && meta.uid() == Uid::effective().as_raw()
                && meta.mode() & 0o077 == 0,
            "network endpoint requires a private, canonical service directory"
        );
        Ok(())
    }

    pub async fn connect(&self) -> Result<UnixStream> {
        // Endpoints can be restarted independently. Check each connection and
        // never transmit bytes before verifying the connected service identity.
        self.check_parent()?;
        let before = fs::symlink_metadata(&self.socket)?;
        ensure!(
            before.file_type().is_socket()
                && before.uid() == Uid::effective().as_raw()
                && before.nlink() == 1,
            "invalid endpoint"
        );
        let stream = UnixStream::connect(&self.socket).await?;
        let after = fs::symlink_metadata(&self.socket)?;
        ensure!(
            before.dev() == after.dev()
                && before.ino() == after.ino()
                && stream.peer_cred()?.uid() == before.uid(),
            "endpoint changed"
        );
        Ok(stream)
    }
}

impl Runtime {
    pub async fn connect_port(
        &self,
        who: &Identity,
        token: &str,
        command: &NetworkCommand,
        id: &str,
        socket: &UnixStream,
    ) -> Result<Option<Response>> {
        let (group, agent, port) = match command {
            NetworkCommand::NetworkInfo { group, agent } => (group, agent, None),
            NetworkCommand::ConnectPort { group, agent, port } => (group, agent, Some(*port)),
        };
        validate::handle(group)?;
        validate::handle(agent)?;
        let (slot, policy) = self.db.read(|db| {
            store::group(db, &who.principal, group, true)?;
            ensure!(!crate::shared::internal(db, group, agent)?, Error::stale());
            let slot = store::current(db, group, agent)?;
            let policy = self
                .cfg
                .catalog
                .authorize(&slot, who)?
                .image
                .network
                .as_ref();
            Ok((slot, policy))
        })?;
        let Some(port) = port else {
            return Ok(Some(Response::Ok(policy.map_or_else(
                || json!({"name":"none","ingress":[],"egress":[]}),
                Network::public,
            ))));
        };
        ensure!(
            !slot.pooled && policy.is_some_and(|p| p.ingress.contains(&port)),
            Error::denied()
        );
        validate::key(id)?;
        let key = Key::group(&who.principal, agent, id, command)?;
        self.db.write(|db| {
            ensure!(
                store::current(db, group, agent)?.id == slot.id,
                Error::stale()
            );
            if key.cached(db)?.is_some() {
                return Err(Error::unknown().into());
            }
            ensure!(
                !self.cfg.storage_pressure()?,
                Error::new("StoragePressure", "host storage below watermark")
            );
            key.begin(db)?;
            store::audit(
                db,
                "connect_port",
                json!({"agent":agent,"group":group,"port":port}),
            )?;
            Ok(())
        })?;
        // The shim owns both the acknowledgement and subsequent raw stream.
        // Retrying an ambiguous handoff must never open a second connection.
        let action = Control::Forward {
            lease: agent.clone(),
            port,
            credential: credential_id(token)?,
        };
        let _ = timeout(
            Duration::from_secs(5),
            shim::call(&self.cfg.slot_dir(&slot), action, Some(socket)),
        )
        .await;
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rules_are_unambiguous_and_paths_are_private() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let private = dir.path().canonicalize()?.join("only");
        crate::config::private(&private)?;
        let mut p = Network {
            name: "docs".into(),
            ingress: vec![8080],
            egress: vec![Route {
                host: "api.test".into(),
                port: 8888,
                socket: private.join("echo.sock"),
            }],
        };
        let validate =
            |p: &Network| p.validate(&dir.path().join("state"), &private.join("agentbox.sock"));
        validate(&p)?;
        assert!(!p.public().to_string().contains("sock"));
        p.ingress.push(8888);
        assert!(validate(&p).is_err());
        p.ingress = vec![8080];
        p.egress[0].socket = private.join("agentbox.sock");
        assert!(validate(&p).is_err());
        for host in [
            "localhost",
            "example host",
            "-invalid",
            "1.2.3.4",
            "example..test",
            "a/../b",
        ] {
            assert!(!hostname(host));
        }
        Ok(())
    }
}

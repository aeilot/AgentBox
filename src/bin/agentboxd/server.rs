//! One authenticated request per UDS connection. Limit unauthenticated time
//! and keep control-plane capacity for stops even during admission pressure.
use crate::{
    config::{self, Config},
    runtime::Runtime,
    store,
};
use agentbox::protocol::{
    Command, Decoder, Error, ExecOptions, ExtendedCommand, GroupCommand, Request, Response, send,
};
use anyhow::{Result, ensure};
use serde::Deserialize;
use std::{
    fs, io,
    os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt},
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::BufReader,
    net::{UnixListener, UnixStream},
    signal::unix::{SignalKind, signal},
    sync::Semaphore,
    task::JoinSet,
    time::timeout,
};

#[derive(Deserialize)]
#[serde(untagged)]
enum Incoming {
    Basic(Command),
    Extended(ExtendedCommand),
    Group(GroupCommand),
    Resource(agentbox::protocol::ResourceCommand),
    Session(agentbox::protocol::SessionCommand),
    Job(agentbox::protocol::JobCommand),
    Archive(agentbox::protocol::ArchiveCommand),
    Volume(agentbox::protocol::VolumeCommand),
    Network(agentbox::protocol::NetworkCommand),
}

pub fn failure(error: anyhow::Error) -> Response {
    let err = error.downcast::<Error>().unwrap_or_else(|e| {
        eprintln!("operation failed: {e:#}");
        Error::internal()
    });
    Response::Error(err)
}
async fn serve_connection(
    runtime: Arc<Runtime>,
    mut socket: UnixStream,
    waits: Arc<Semaphore>,
) -> Result<()> {
    let response = async {
        let mut reader = BufReader::new(&mut socket);
        let request: Request<Incoming> = timeout(
            Duration::from_secs(4),
            Decoder::default().receive(&mut reader),
        )
        .await
        .map_err(|_| Error::invalid("request timeout"))??;
        ensure!(
            reader.buffer().is_empty(),
            Error::invalid("wait for the response before streaming")
        );
        let who = config::authenticate(&runtime.cfg.state, &request.token)?;
        ensure!(
            request.v == agentbox::protocol::VERSION,
            Error::invalid("invalid protocol version")
        );
        let (command, context) = match request.command {
            Incoming::Basic(command) => (command, ExecOptions::default()),
            Incoming::Volume(command) => {
                return runtime
                    .volume_command(
                        &who,
                        &request.token,
                        &command,
                        request.id.as_deref().unwrap_or_default(),
                        &mut socket,
                    )
                    .await
                    .map(Some);
            }
            Incoming::Resource(command) => {
                return runtime
                    .resource_command(&who, &command, request.id.as_deref().unwrap_or_default())
                    .map(Some);
            }
            Incoming::Archive(command) => {
                return runtime
                    .archive(
                        &who,
                        &request.token,
                        &command,
                        request.id.as_deref().unwrap_or_default(),
                        &mut socket,
                    )
                    .await
                    .map(Some);
            }
            Incoming::Network(command) => {
                return runtime
                    .connect_port(
                        &who,
                        &request.token,
                        &command,
                        request.id.as_deref().unwrap_or_default(),
                        &socket,
                    )
                    .await;
            }
            Incoming::Job(command) => {
                return runtime
                    .job_command(&who, command, request.id.as_deref().unwrap_or_default())
                    .await
                    .map(Some);
            }
            Incoming::Session(command) => {
                let _permit = waits.try_acquire().map_err(|_| Error::capacity())?;
                return runtime
                    .session_command(
                        &who,
                        &request.token,
                        &command,
                        request.id.as_deref().unwrap_or_default(),
                    )
                    .await
                    .map(Some);
            }
            Incoming::Extended(ExtendedCommand::Exec {
                group,
                agent,
                argv,
                timeout_s,
                context,
            }) => (
                Command::Exec {
                    group,
                    agent,
                    argv,
                    timeout_s,
                },
                context,
            ),
            Incoming::Group(command) => {
                return runtime
                    .group_command(&who, &command, request.id.as_deref().unwrap_or_default())
                    .map(Some);
            }
        };
        let request = Request {
            v: request.v,
            token: request.token,
            id: request.id,
            command,
        };
        let _permit = if matches!(
            request.command,
            Command::Spawn { .. } | Command::Reclaimed { .. }
        ) {
            Some(waits.try_acquire().map_err(|_| Error::capacity())?)
        } else {
            None
        };
        runtime.dispatch(who, request, context, &socket).await
    }
    .await;
    if let Some(response) = response.unwrap_or_else(|e| Some(failure(e))) {
        let _ = timeout(Duration::from_secs(4), send(&mut socket, &response)).await;
    }
    Ok(())
}

fn listen(cfg: &Config) -> Result<UnixListener> {
    let path = &cfg.socket;
    match fs::symlink_metadata(path) {
        Ok(meta) => {
            ensure!(
                meta.file_type().is_socket()
                    && meta.uid() == nix::unistd::Uid::effective().as_raw(),
                "refusing to replace unrelated socket path"
            );
            ensure!(
                matches!(std::os::unix::net::UnixStream::connect(path),
                    Err(e) if e.kind()==io::ErrorKind::ConnectionRefused),
                "socket is in use"
            );
            fs::remove_file(path)?;
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => (),
        Err(e) => return Err(e.into()),
    }
    let listener = UnixListener::bind(path)?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o660))?;
    Ok(listener)
}

pub async fn serve(cfg: Config) -> Result<()> {
    let lock = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(cfg.state.join("writer.lock"))?;
    lock.try_lock()
        .map_err(|_| anyhow::anyhow!("state directory is already in use"))?;
    let mut term = signal(SignalKind::terminate())?;
    let mut interrupt = signal(SignalKind::interrupt())?;
    let mut handoff = signal(SignalKind::user_defined1())?;
    if cfg.pool.configured() {
        config::prepare_pool_controls(&cfg.state)?;
    }
    let runtime = Runtime::open(cfg)?;
    runtime.reconcile(true).await?;
    let listener = listen(&runtime.cfg)?;
    let supervisor = tokio::spawn(runtime.clone().supervise());
    let waits = Arc::new(Semaphore::new(64));
    let mut requests = JoinSet::new();
    eprintln!(
        "listening at {} (dev={}, hvf_managed={}, cgroups={}, pool={})",
        runtime.cfg.socket.display(),
        runtime.cfg.catalog.primary.image.development(),
        runtime.cfg.catalog.primary.image.hvf_managed(),
        runtime.cfg.cgroup.is_some(),
        runtime.cfg.pool.strategy()
    );
    let drain = loop {
        tokio::select! {
            _=term.recv()=>break true,
            _=interrupt.recv()=>break true,
            _=handoff.recv()=>break false,
            Some(result)=requests.join_next(),if !requests.is_empty()=>{
                if let Err(e)=result{eprintln!("request task: {e:#}");}
            }
            connection=listener.accept(),if requests.len()<128=>{
                let (socket,_)=connection?;
                requests.spawn(serve_connection(runtime.clone(),socket,waits.clone()));
            }
        }
    };
    drop(listener);
    fs::remove_file(&runtime.cfg.socket)?;
    requests.shutdown().await;
    supervisor.abort();
    let _ = supervisor.await;
    if drain {
        runtime.db.write(|db| {
            for s in store::slots(db)? {
                store::retire(db, &s.id)?;
            }
            Ok(())
        })?;
        runtime.reconcile(false).await?;
        ensure!(
            runtime.db.read(store::slots)?.is_empty(),
            "unconfirmed exits retained for reconciliation"
        );
    }
    Ok(())
}

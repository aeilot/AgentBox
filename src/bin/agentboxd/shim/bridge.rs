//! A single private VM's data plane. Only the supervisor can create streams.
//! Odd IDs are guest requests for an approved Unix endpoint. Even IDs are
//! authenticated inbound client FDs. IDs never repeat during a lease.
use super::IO_LIMIT;
use crate::network::Network;
use agentbox::protocol::{Decoder, Error, MAX_CHUNK, Response, send};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{collections::HashMap, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt, BufReader},
    net::UnixStream,
    sync::{mpsc, oneshot},
    task::{JoinHandle, JoinSet},
    time::{Instant, interval, timeout},
};

const LIMIT: usize = 16;
const IDLE: Duration = Duration::from_secs(60);

#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Frame {
    Ready,
    Ping,
    Pong,
    Open { id: u64, port: u16 },
    Opened { id: u64 },
    Data { id: u64, data: String },
    Ack { id: u64 },
    Eof { id: u64 },
    Close { id: u64 },
}

struct Forward {
    port: u16,
    stream: UnixStream,
}

pub(super) struct Bridge {
    credential: [u8; 32],
    ports: Vec<u16>,
    forwards: mpsc::Sender<Forward>,
    stop: Option<oneshot::Sender<()>>,
    task: JoinHandle<Result<()>>,
}

impl Bridge {
    pub async fn start(policy: Network, credential: [u8; 32]) -> Result<Self> {
        let mut socket = BufReader::new(UnixStream::connect("vmm/network.sock").await?);
        send(socket.get_mut(), &policy.public()).await?;
        let reply = Decoder::default().receive::<Frame>(&mut socket).await?;
        ensure!(matches!(reply, Frame::Ready), "guest network unavailable");
        let ports = policy.ingress.clone();
        let (tx, rx) = mpsc::channel(LIMIT);
        let (stop, closing) = oneshot::channel();
        let task = tokio::spawn(run(policy, socket, rx, closing));
        Ok(Self {
            credential,
            ports,
            forwards: tx,
            stop: Some(stop),
            task,
        })
    }

    pub fn failed(&self) -> bool {
        self.task.is_finished()
    }

    pub async fn forward(&self, port: u16, credential: [u8; 32], mut stream: UnixStream) {
        if self.credential != credential || !self.ports.contains(&port) {
            let _ = send(&mut stream, &Response::Error(Error::denied())).await;
        } else if let Err(e) = self.forwards.try_send(Forward { port, stream }) {
            let _ = send(
                &mut e.into_inner().stream,
                &Response::Error(Error::capacity()),
            )
            .await;
        }
    }

    pub async fn close(mut self) -> Result<()> {
        if let Some(stop) = self.stop.take() {
            let _ = stop.send(());
        }
        (&mut self.task).await?
    }
}
impl Drop for Bridge {
    fn drop(&mut self) {
        self.task.abort();
    }
}

struct Pipe {
    id: u64,
    input: mpsc::Receiver<Frame>,
    output: mpsc::Sender<Frame>,
}

impl Pipe {
    async fn forward(&mut self, mut client: Forward) -> Result<()> {
        let id = self.id;
        self.output
            .send(Frame::Open {
                id,
                port: client.port,
            })
            .await?;
        if !matches!(
            timeout(IO_LIMIT, self.input.recv()).await,
            Ok(Some(Frame::Opened { .. }))
        ) {
            let error = Error::new("PortClosed", "guest port unavailable");
            let _ = send(&mut client.stream, &Response::Error(error)).await;
            return Ok(());
        }
        send(
            &mut client.stream,
            &Response::Ok(json!({"port":client.port})),
        )
        .await?;
        self.pump(client.stream).await
    }

    async fn pump(&mut self, mut stream: UnixStream) -> Result<()> {
        let id = self.id;
        let (mut read_open, mut write_open, mut credit) = (true, true, true);
        let mut buf = vec![0; MAX_CHUNK];
        while read_open || write_open {
            tokio::select! {
                _=tokio::time::sleep(IDLE)=>break,
                n=stream.read(&mut buf),if read_open && credit=>{
                    let n=n?;
                    if n==0 {
                        read_open=false;
                        self.output.send(Frame::Eof{id}).await?;
                    } else {
                        credit=false;
                        self.output.send(Frame::Data{id,data:STANDARD.encode(&buf[..n])}).await?;
                    }
                }
                frame=self.input.recv()=>match frame {
                    Some(Frame::Ack{..}) if !credit=>credit=true,
                    Some(Frame::Data{data,..}) if write_open=>{
                        ensure!(data.len()<=MAX_CHUNK.div_ceil(3)*4,"oversized packet");
                        let bytes=STANDARD.decode(data)?;
                        ensure!((1..=MAX_CHUNK).contains(&bytes.len()),"invalid packet");
                        timeout(IO_LIMIT,stream.write_all(&bytes)).await??;
                        self.output.send(Frame::Ack{id}).await?;
                    }
                    Some(Frame::Eof{..}) if write_open=>{
                        write_open=false;
                        stream.shutdown().await?;
                    }
                    _=>break,
                },
            }
        }
        Ok(())
    }
}

#[derive(Default)]
struct Streams {
    ports: HashMap<u64, mpsc::Sender<Frame>>,
    tasks: JoinSet<()>,
}
impl Streams {
    fn open(&mut self, id: u64, output: &mpsc::Sender<Frame>) -> Pipe {
        let (tx, rx) = mpsc::channel(4);
        self.ports.insert(id, tx);
        Pipe {
            id,
            input: rx,
            output: output.clone(),
        }
    }
    fn full(&self) -> bool {
        self.ports.len() >= LIMIT
    }
}

async fn run(
    policy: Network,
    mut socket: BufReader<UnixStream>,
    mut forwards: mpsc::Receiver<Forward>,
    mut closing: oneshot::Receiver<()>,
) -> Result<()> {
    let mut streams = Streams::default();
    let (tx, mut rx) = mpsc::channel(LIMIT * 4);
    let mut decoder = Decoder::default();
    let (mut next, mut high) = (0u64, 0u64);
    let mut ping = interval(Duration::from_secs(2));
    let mut last = Instant::now();
    loop {
        let out = tokio::select! {
            _=&mut closing=>break,
            _=ping.tick()=>{
                ensure!(last.elapsed()<Duration::from_secs(12),"network heartbeat lost");
                Frame::Ping
            }
            Some(done)=streams.tasks.join_next(), if !streams.tasks.is_empty()=>{
                done?;
                continue
            }
            Some(frame)=rx.recv()=>{
                if let Frame::Close{id}=frame {
                    streams.ports.remove(&id);
                }
                frame
            }
            Some(mut client)=forwards.recv()=>{
                if streams.full(){
                    let _=send(&mut client.stream,&Response::Error(Error::capacity())).await;
                    continue
                }
                next=next.checked_add(2).context("stream IDs exhausted")?;
                let mut pipe=streams.open(next,&tx);
                streams.tasks.spawn(async move {
                    let _=pipe.forward(client).await;
                    let _=pipe.output.send(Frame::Close{id:pipe.id}).await;
                });
                continue
            }
            frame=decoder.receive::<Frame>(&mut socket)=>match frame? {
                Frame::Pong=>{last=Instant::now();continue}
                Frame::Open{id,port}=>{
                    ensure!(id%2==1 && id>high,"invalid stream ID");
                    high=id;
                    if !streams.full() && let Some(route)=policy.egress.iter().find(|r|r.port==port) {
                        let mut pipe=streams.open(id,&tx);
                        let route=route.clone();
                        streams.tasks.spawn(async move {
                            if let Ok(Ok(stream))=timeout(IO_LIMIT,route.connect()).await
                                && pipe.output.send(Frame::Opened{id}).await.is_ok(){
                                let _=pipe.pump(stream).await;
                            }
                            let _=pipe.output.send(Frame::Close{id}).await;
                        });
                        continue;
                    }
                    Frame::Close{id}
                }
                packet=>{
                    let id=match packet {
                        Frame::Ack{id}|Frame::Opened{id}|Frame::Data{id,..}|Frame::Eof{id}|Frame::Close{id}=>id,
                        _=>anyhow::bail!("unexpected network frame"),
                    };
                    // Late packets for a closed stream cannot reach another one.
                    if let Some(target)=streams.ports.get(&id)
                        && matches!(target.try_send(packet),Err(mpsc::error::TrySendError::Full(_))) {
                        anyhow::bail!("network receive window exceeded");
                    }
                    continue
                }
            }
        };
        timeout(IO_LIMIT, send(socket.get_mut(), &out)).await??;
    }
    streams.tasks.shutdown().await;
    Ok(())
}

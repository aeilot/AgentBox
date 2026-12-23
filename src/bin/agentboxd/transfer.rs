//! The daemon authenticates a request once, then gives its stream to the VM's shim.
//! Transfer one byte before the JSON command so recvmsg never consumes frame bytes.
use nix::sys::socket::{ControlMessage, ControlMessageOwned, MsgFlags, recvmsg, sendmsg};
use std::{
    io::{self, IoSlice, IoSliceMut},
    os::fd::{AsRawFd, FromRawFd, OwnedFd},
};
use tokio::{io::Interest, net::UnixStream};

pub async fn pass(socket: &UnixStream, client: Option<&UnixStream>) -> io::Result<()> {
    loop {
        socket.writable().await?;
        let result = socket.try_io(Interest::WRITABLE, || {
            let marker = [u8::from(client.is_some())];
            let iov = [IoSlice::new(&marker)];
            let fds;
            let rights;
            let cmsg: &[ControlMessage<'_>] = if let Some(stream) = client {
                fds = [stream.as_raw_fd()];
                rights = [ControlMessage::ScmRights(&fds)];
                &rights
            } else {
                &[]
            };
            let n = sendmsg::<()>(socket.as_raw_fd(), &iov, cmsg, MsgFlags::empty(), None)?;
            if n != 1 {
                return Err(io::ErrorKind::WriteZero.into());
            }
            Ok(())
        });
        if !matches!(result,Err(ref e) if e.kind()==io::ErrorKind::WouldBlock) {
            return result;
        }
    }
}

pub async fn take(socket: &UnixStream) -> io::Result<Option<UnixStream>> {
    loop {
        socket.readable().await?;
        let result = socket.try_io(Interest::READABLE, || {
            let mut marker = [0u8; 1];
            let mut iov = [IoSliceMut::new(&mut marker)];
            let mut space = nix::cmsg_space!([i32; 1]);
            #[cfg(target_os = "linux")]
            let flags = MsgFlags::MSG_CMSG_CLOEXEC;
            #[cfg(not(target_os = "linux"))]
            let flags = MsgFlags::empty();
            let msg = recvmsg::<()>(socket.as_raw_fd(), &mut iov, Some(&mut space), flags)?;
            if msg.bytes != 1 {
                return Err(io::ErrorKind::UnexpectedEof.into());
            }
            let mut fds = Vec::new();
            for ancillary in msg.cmsgs()? {
                if let ControlMessageOwned::ScmRights(raw) = ancillary {
                    for fd in raw {
                        // SAFETY: recvmsg installs a new descriptor in this process per right.
                        fds.push(unsafe { OwnedFd::from_raw_fd(fd) });
                    }
                }
            }
            match (marker[0], fds.len()) {
                (0, 0) => Ok(None),
                (1, 1) => {
                    let fd = fds.pop().unwrap();
                    #[cfg(not(target_os = "linux"))]
                    nix::fcntl::fcntl(
                        &fd,
                        nix::fcntl::FcntlArg::F_SETFD(nix::fcntl::FdFlag::FD_CLOEXEC),
                    )?;
                    let stream = std::os::unix::net::UnixStream::from(fd);
                    stream.set_nonblocking(true)?;
                    Ok(Some(UnixStream::from_std(stream)?))
                }
                _ => Err(io::ErrorKind::InvalidData.into()),
            }
        });
        if !matches!(result,Err(ref e) if e.kind()==io::ErrorKind::WouldBlock) {
            return result;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    #[tokio::test]
    async fn connection_survives_original_owner() {
        let (a, b) = UnixStream::pair().unwrap();
        let (original, mut peer) = UnixStream::pair().unwrap();
        pass(&a, Some(&original)).await.unwrap();
        drop(original);
        drop(a);
        let mut client = take(&b).await.unwrap().unwrap();
        client.write_all(b"ok").await.unwrap();
        let mut data = [0; 2];
        peer.read_exact(&mut data).await.unwrap();
        assert_eq!(&data, b"ok");
    }
}

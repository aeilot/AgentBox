//! Integrity checks for local Apple Silicon artifacts. Only the daemon or a shim sealing
//! its own initial snapshot can create a seal. No sidecars or disk caches.
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs::{File, OpenOptions},
    io::Read,
    os::unix::fs::{FileExt, MetadataExt, OpenOptionsExt},
    path::Path,
    thread,
};

const BLOCK: usize = 4 << 20;
const READ_SIZE: usize = 512 << 10;
const LANES: usize = 4;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Seal {
    pub(super) digest: String,
    length: u64,
    blocks: Vec<[u8; 32]>,
}

fn open(path: &Path) -> Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    ensure!(file.metadata()?.is_file(), "expected a regular artifact");
    Ok(file)
}

impl Seal {
    // The public identity is still SHA-256 of the entire file. Bind each
    // ordered block to those same bytes in the same read, before admission.
    pub fn pin(path: &Path) -> Result<Self> {
        Self::pin_checked(path, |_| Ok(()))
    }

    pub(super) fn pin_checked(
        path: &Path,
        check_prefix: impl Fn(&[u8]) -> Result<()>,
    ) -> Result<Self> {
        let mut file = open(path)?;
        let length = file.metadata()?.len();
        ensure!(length > 0, "empty artifact");
        let mut whole = Sha256::new();
        let mut blocks = Vec::new();
        // Both hashes must see the very same immutable bytes. Limit the
        // temporary buffer and the number of concurrent hashers per seal.
        let mut buf = vec![0; length.min(BLOCK as u64) as usize];
        let mut left = length;
        while left > 0 {
            let n = left.min(BLOCK as u64) as usize;
            file.read_exact(&mut buf[..n])?;
            let bytes = &buf[..n];
            if blocks.is_empty() {
                check_prefix(bytes)?;
            }
            let block = if length <= BLOCK as u64 {
                whole.update(bytes);
                whole.clone().finalize()
            } else {
                thread::scope(|scope| -> Result<_> {
                    let hash =
                        thread::Builder::new().spawn_scoped(scope, || Sha256::digest(bytes))?;
                    whole.update(bytes);
                    hash.join()
                        .map_err(|_| anyhow::anyhow!("block hasher failed"))
                })?
            };
            blocks.push(block.into());
            left -= n as u64;
        }
        ensure!(file.metadata()?.len() == length, "artifact changed size");
        Ok(Self {
            digest: hex::encode(whole.finalize()),
            length,
            blocks,
        })
    }
}

/// Share a fixed number of readers across the entire verification, independent
/// of artifact sizes. Read every byte again, including an incomplete last block.
pub fn verify(files: &[(&Path, &Seal)]) -> Result<()> {
    verify_with_ramdisk(files, None)
}

/// An unlinked VZ ramdisk must be authenticated on the exact open file
/// description inherited by the worker. No pathname can resolve to it.
pub(super) fn verify_with_ramdisk(
    files: &[(&Path, &Seal)],
    ramdisk: Option<(&File, &Seal)>,
) -> Result<()> {
    let mut opened = Vec::new();
    for &(path, seal) in files {
        opened.push((Some(path), open(path)?, seal));
    }
    if let Some((file, seal)) = ramdisk {
        let meta = file.metadata()?;
        ensure!(
            meta.is_file() && meta.nlink() == 0,
            "expected anonymous initrd"
        );
        opened.push((None, file.try_clone()?, seal));
    }
    let mut checks = Vec::new();
    for (_, file, seal) in &opened {
        ensure!(
            seal.length != 0
                && file.metadata()?.len() == seal.length
                && seal.blocks.len() as u64 == seal.length.div_ceil(BLOCK as u64),
            "artifact length changed"
        );
        for (i, expected) in seal.blocks.iter().enumerate() {
            let offset = i as u64 * BLOCK as u64;
            let len = (seal.length - offset).min(BLOCK as u64) as usize;
            checks.push((file, offset, len, expected));
        }
    }
    let verify_lane = |lane: usize| -> Result<()> {
        let mut buf = vec![0; READ_SIZE];
        for &(file, offset, len, expected) in checks.iter().skip(lane).step_by(LANES) {
            let mut block = Sha256::new();
            for i in (0..len).step_by(READ_SIZE) {
                let bytes = &mut buf[..(len - i).min(READ_SIZE)];
                file.read_exact_at(bytes, offset + i as u64)?;
                block.update(bytes);
            }
            let actual: [u8; 32] = block.finalize().into();
            ensure!(&actual == expected, "artifact block changed");
        }
        Ok(())
    };
    thread::scope(|scope| -> Result<()> {
        let mut readers = Vec::new();
        for lane in 1..LANES.min(checks.len()) {
            readers.push(thread::Builder::new().spawn_scoped(scope, move || verify_lane(lane))?);
        }
        verify_lane(0)?;
        for reader in readers {
            reader
                .join()
                .map_err(|_| anyhow::anyhow!("artifact reader failed"))??;
        }
        Ok(())
    })?;
    for (path, file, seal) in opened {
        let before = file.metadata()?;
        let Some(path) = path else {
            ensure!(
                before.nlink() == 0 && before.len() == seal.length,
                "private initrd changed"
            );
            continue;
        };
        let current = path.symlink_metadata()?;
        ensure!(
            current.len() == seal.length
                && current.dev() == before.dev()
                && current.ino() == before.ino(),
            "artifact replaced while verifying"
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, os::unix::fs::symlink};

    #[test]
    fn checks_every_byte_and_rejects_swaps_truncation_and_growth() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("file");
        let mut data = vec![1; BLOCK * 2 + 1];
        data[BLOCK] = 2;
        fs::write(&path, &data)?;
        let seal = Seal::pin(&path)?;
        assert_eq!(seal.digest, super::super::checksum(&path)?);
        let check = || verify(&[(&path, &seal)]);
        check()?;
        for index in [0, READ_SIZE - 1, READ_SIZE, BLOCK - 1, BLOCK, 2 * BLOCK] {
            let file = File::options().write(true).open(&path)?;
            file.write_all_at(&[7], index as u64)?;
            assert!(check().is_err());
            file.write_all_at(&[data[index]], index as u64)?;
        }
        data.swap(0, BLOCK);
        fs::write(&path, &data)?;
        assert!(check().is_err());
        data.swap(0, BLOCK);
        fs::write(&path, &data[..2 * BLOCK])?;
        assert!(check().is_err());
        data.push(0);
        fs::write(&path, &data)?;
        assert!(check().is_err());
        let link = dir.path().join("link");
        symlink(&path, &link)?;
        assert!(Seal::pin(&link).is_err());
        Ok(())
    }
}

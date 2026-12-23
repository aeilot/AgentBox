//! Portable transfer records, also used for versioned Group workspaces.
//! No host paths are interpreted by the daemon.
use crate::{Error, Result};
use sha2::{Digest, Sha256};
use std::collections::HashMap;

pub const MAX_TREE: usize = 16 << 20;
pub const MAX_FILE: usize = 8 << 20;
const MAGIC: &[u8] = b"ABXT\x01";

pub struct FileTree(Vec<u8>);

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Kind {
    Directory,
    File,
    Executable,
}

pub struct Entry<'a> {
    pub path: &'a str,
    pub kind: Kind,
    pub data: &'a [u8],
}

fn invalid() -> Error {
    Error::invalid("invalid or oversized file tree")
}

fn take<'a>(bytes: &mut &'a [u8], size: usize) -> Result<&'a [u8]> {
    let (block, rest) = bytes.split_at_checked(size).ok_or_else(invalid)?;
    *bytes = rest;
    Ok(block)
}

pub fn parse(bytes: &[u8]) -> Result<Vec<Entry<'_>>> {
    if bytes.len() <= MAGIC.len() + 32 || bytes.len() > MAX_TREE {
        return Err(invalid());
    }
    let (data, checksum) = bytes.split_at(bytes.len() - 32);
    if &Sha256::digest(data)[..] != checksum {
        return Err(invalid());
    }
    let mut rest = data.strip_prefix(MAGIC).ok_or_else(invalid)?;
    let mut paths = HashMap::new();
    let mut result = Vec::new();
    while !rest.is_empty() {
        let header = take(&mut rest, 7)?;
        let length = u16::from_be_bytes([header[0], header[1]]) as usize;
        let kind = match header[2] {
            0 => Kind::Directory,
            1 => Kind::File,
            2 => Kind::Executable,
            _ => return Err(invalid()),
        };
        let size = u32::from_be_bytes(header[3..].try_into().unwrap()) as usize;
        if result.len() >= 2048
            || length > 2048
            || size > MAX_FILE
            || (kind == Kind::Directory && size != 0)
        {
            return Err(invalid());
        }
        let path = std::str::from_utf8(take(&mut rest, length)?).map_err(|_| invalid())?;
        if path.contains(['\0', '\\'])
            || path.split('/').count() > 48
            || path
                .split('/')
                .any(|p| matches!(p, "" | "." | "..") || p.len() > 255)
        {
            return Err(invalid());
        }
        match path.rsplit_once('/') {
            None if paths.is_empty() => (),
            Some((parent, _)) if paths.get(parent) == Some(&Kind::Directory) => (),
            _ => return Err(invalid()),
        }
        if paths.insert(path, kind).is_some() {
            return Err(invalid());
        }
        result.push(Entry {
            path,
            kind,
            data: take(&mut rest, size)?,
        });
    }
    if result.is_empty() {
        return Err(invalid());
    }
    Ok(result)
}

impl FileTree {
    pub fn from_bytes(data: Vec<u8>) -> Result<Self> {
        parse(&data)?;
        Ok(Self(data))
    }
    /// Include the root entry and list directories before their children.
    pub fn from_entries<'a>(entries: impl IntoIterator<Item = Entry<'a>>) -> Result<Self> {
        let mut buf = MAGIC.to_vec();
        for entry in entries {
            if entry.path.len() > 2048
                || entry.data.len() > MAX_FILE
                || buf.len() + entry.path.len() + entry.data.len() + 7 + 32 > MAX_TREE
            {
                return Err(invalid());
            }
            buf.extend((entry.path.len() as u16).to_be_bytes());
            buf.push(entry.kind as u8);
            buf.extend((entry.data.len() as u32).to_be_bytes());
            buf.extend(entry.path.as_bytes());
            buf.extend(entry.data);
        }
        buf.extend(Sha256::digest(&buf));
        Self::from_bytes(buf)
    }
    pub fn as_bytes(&self) -> &[u8] {
        &self.0
    }
    pub fn entries(&self) -> Result<Vec<Entry<'_>>> {
        parse(&self.0)
    }
    pub fn digest(&self) -> String {
        hex::encode(Sha256::digest(&self.0))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn unique_paths_one_root_and_complete_digest() {
        let dir = |path| Entry {
            path,
            kind: Kind::Directory,
            data: b"",
        };
        let file = |path| Entry {
            path,
            kind: Kind::File,
            data: b"\0\xff",
        };
        let tree = FileTree::from_entries([dir("app"), file("app/文")]).unwrap();
        assert_eq!(tree.entries().unwrap()[1].data, b"\0\xff");
        assert!(FileTree::from_entries([dir("app"), file("app/..")]).is_err());
        assert!(FileTree::from_entries([file("app"), file("app/a")]).is_err());
        assert!(FileTree::from_entries([dir("app"), dir("app/z"), dir("app/z")]).is_err());
        assert!(FileTree::from_entries([dir("app"), dir("other")]).is_err());
        let mut data = tree.0;
        data.pop();
        assert!(FileTree::from_bytes(data).is_err());
    }
}

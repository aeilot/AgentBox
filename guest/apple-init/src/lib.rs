//! Pure protocol validation, shared by the guest and host-side unit tests.
use anyhow::{Result, ensure};
use serde::Deserialize;
use std::collections::BTreeMap;

pub const MAX_FRAME: usize = 256 * 1024;
pub const MAX_PENDING: usize = 512 * 1024;
pub const CHUNK: usize = 8192;
pub const PROTOCOL: u32 = 7;
pub const LANES: usize = 8;

pub fn id(s: &str) -> bool {
    s.len() == 32
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Context {
    pub cwd: Option<String>,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
}

impl Context {
    pub fn directory(&self) -> Result<Vec<&str>> {
        let mut path = self.cwd.as_deref().unwrap_or("/workspace").split('/');
        ensure!(
            path.next() == Some("") && path.next() == Some("workspace"),
            "invalid workspace path"
        );
        let names: Vec<_> = path.collect();
        ensure!(
            names
                .iter()
                .all(|s| !matches!(*s, "" | "." | "..") && !s.contains('\0')),
            "invalid component"
        );
        Ok(names)
    }

    pub fn permitted(&self) -> bool {
        self.env.iter().all(|(key, value)| {
            let first = key.as_bytes().first();
            first.is_some_and(|c| c.is_ascii_alphabetic() || *c == b'_')
                && key.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
                && !matches!(key.as_str(), "HOME" | "PWD" | "OLDPWD" | "LANG")
                && !["AGENTBOX_", "LD_", "DYLD_", "PYTHON", "LC_"]
                    .iter()
                    .any(|p| key.starts_with(p))
                && !value.contains('\0')
        })
    }
}

#[derive(Clone, Copy, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Window {
    pub rows: u16,
    pub cols: u16,
}
impl Window {
    pub fn valid(self) -> bool {
        (1..=4096).contains(&self.rows) && (1..=4096).contains(&self.cols)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub epoch: String,
    pub execution: String,
    pub body: Command,
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Command {
    Exec {
        argv: Vec<String>,
        #[serde(default)]
        context: Context,
        #[serde(default)]
        service: bool,
        terminal: Option<Window>,
        lane: Option<usize>,
    },
    Stdin {
        data: String,
    },
    Eof,
    Cancel,
    Signal {
        number: i32,
    },
    Resize {
        rows: u16,
        cols: u16,
    },
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Handshake {
    Prepare {
        version: u32,
    },
    Probe {
        nonce: String,
    },
    Verify {
        nonce: String,
        challenge: String,
        seed: String,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Barrier {
    pub op: String,
    pub epoch: String,
    pub nonce: String,
}

#[derive(Default)]
pub struct Frames {
    pending: Vec<u8>,
}

impl Frames {
    pub fn push(&mut self, bytes: &[u8]) -> Result<()> {
        ensure!(
            bytes.len() <= MAX_FRAME - self.pending.len(),
            "oversized frame"
        );
        self.pending.extend_from_slice(bytes);
        Ok(())
    }
    pub fn take(&mut self) -> Option<Vec<u8>> {
        let end = self.pending.iter().position(|b| *b == b'\n')?;
        Some(self.pending.drain(..=end).collect())
    }
    pub fn clean(&self) -> bool {
        self.pending.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scope_and_identifiers() {
        for bad in [
            "/",
            "relative",
            "/workspace/",
            "/workspace/..",
            "/workspace/a/./b",
            "/workspace/a//b",
            "/workspace2",
            "/workspace/zero\0",
        ] {
            let c = Context {
                cwd: Some(bad.into()),
                ..Default::default()
            };
            assert!(c.directory().is_err());
        }
        let good = Context {
            cwd: Some("/workspace/app/源".into()),
            ..Default::default()
        };
        assert_eq!(good.directory().unwrap(), vec!["app", "源"]);
        assert!(id(&"d".repeat(32)));
        assert!(!id(&"d".repeat(31)) && !id(&"F".repeat(32)));
    }

    #[test]
    fn environment_and_window() {
        for name in [
            "",
            "1",
            "LD_DEBUG",
            "LANG",
            "HOME",
            "AGENTBOX_TOKEN",
            "PYTHONPATH",
            "LC_MESSAGES",
            "DYLD_FRAMEWORK_PATH",
            "K=",
        ] {
            let c = Context {
                env: [(name.into(), "v".into())].into(),
                ..Default::default()
            };
            assert!(!c.permitted());
        }
        assert!(
            !Window { rows: 0, cols: 1 }.valid()
                && !Window {
                    rows: 1,
                    cols: 4097
                }
                .valid()
        );
        assert!(Window { rows: 24, cols: 80 }.valid());
    }

    #[test]
    fn residual_frames_and_limits() -> Result<()> {
        let mut f = Frames::default();
        f.push(b"a")?;
        assert!(f.take().is_none());
        f.push(b"b\nc\npartial")?;
        assert_eq!(f.take().unwrap(), b"ab\n");
        assert_eq!(f.take().unwrap(), b"c\n");
        assert!(!f.clean());
        assert!(f.push(&vec![0; MAX_FRAME]).is_err());
        Ok(())
    }

    #[test]
    fn reject_unknown_operations_and_fields() {
        for raw in [
            r#"{"op":"exec","argv":["true"],"extra":false}"#,
            r#"{"op":"other"}"#,
            r#"{"op":"stdin","data":3}"#,
            r#"{"op":"exec","argv":[],"context":{"host":"x"}}"#,
        ] {
            assert!(serde_json::from_str::<Command>(raw).is_err());
        }
        assert!(
            serde_json::from_str::<Handshake>(r#"{"op":"probe","nonce":"x","argv":[]}"#).is_err()
        );
    }
}

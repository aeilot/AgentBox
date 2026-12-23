//! Optional Linux host headroom. This estimate supplements hard reservation
//! accounting. Do not launch on a missing reading or evict user state on a guess.
use crate::{config::Config, store::Slot};
use agentbox::Error;
use anyhow::{Result, ensure};

fn parse_available(input: &str) -> Option<u64> {
    let mut fields = input
        .lines()
        .find_map(|l| l.strip_prefix("MemAvailable:"))?
        .split_ascii_whitespace();
    let kib: u64 = fields.next()?.parse().ok()?;
    (fields.next()? == "kB" && fields.next().is_none()).then_some(kib / 1024)
}

#[derive(Clone, Copy)]
pub struct Headroom {
    pub threshold: u64,
    pub available: Option<u64>,
}

impl Headroom {
    pub fn read(threshold: u64) -> Self {
        let available = if cfg!(target_os = "linux") && threshold > 0 {
            std::fs::read_to_string("/proc/meminfo")
                .ok()
                .and_then(|s| parse_available(&s))
        } else {
            None
        };
        Self {
            threshold,
            available,
        }
    }
    pub fn blocked(self) -> bool {
        self.threshold > 0 && self.available.is_none_or(|n| n < self.threshold)
    }
    pub fn admit(self) -> Result<()> {
        ensure!(
            !self.blocked(),
            Error::new(
                "MemoryPressure",
                "host memory below watermark or unavailable"
            )
        );
        Ok(())
    }
    pub fn measured_low(self) -> bool {
        self.available.is_some() && self.blocked()
    }
    /// A new VM can fill its entire reservation while other boots are in flight.
    /// Count those reservations in full even if some pages are already faulted in.
    pub fn launches(self, slots: &[Slot], slot_mib: u64) -> usize {
        if self.threshold == 0 {
            return usize::MAX;
        }
        let pending: u64 = slots
            .iter()
            .filter(|s| s.state == "preparing")
            .map(|s| s.reserved_mib)
            .sum();
        let free = self
            .available
            .unwrap_or_default()
            .saturating_sub(self.threshold)
            .saturating_sub(pending);
        (free / slot_mib) as usize
    }
}

impl Config {
    pub fn memory_headroom(&self) -> Headroom {
        Headroom::read(self.min_available_memory_mib)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_one_linux_estimate_and_distinguish_a_missing_sample() {
        assert_eq!(
            parse_available("MemFree: 9 kB\nMemAvailable:    2049 kB\n"),
            Some(2)
        );
        assert_eq!(parse_available("MemAvailable: 4096 B"), None);
        assert_eq!(parse_available("MemFree: 40960 kB"), None);
        let enabled = Headroom {
            threshold: 128,
            available: None,
        };
        assert!(enabled.blocked() && !enabled.measured_low());
        assert!(!Headroom::read(0).blocked());
        assert_eq!(
            Headroom {
                available: Some(895),
                ..enabled
            }
            .launches(&[], 768),
            0
        );
        assert_eq!(
            Headroom {
                available: Some(896),
                ..enabled
            }
            .launches(&[], 768),
            1
        );
    }
}

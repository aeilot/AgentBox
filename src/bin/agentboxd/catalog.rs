//! The operator approves an immutable machine shape. A tenant can only select
//! from these shapes and never supplies a path, QEMU argument or reservation.
use crate::{
    config::{Config, Identity, Pool},
    network::Network,
    store::Slot,
    vm::{self, Image},
};
use agentbox::protocol::{self as wire, Error, Profile};
use anyhow::{Result, ensure};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    path::{Path, PathBuf},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    image_dir: PathBuf,
    image_digest: String,
    vcpus: u32,
    guest_memory_mib: u32,
    slot_memory_mib: u64,
    network: Option<Network>,
    tools: Option<String>,
}

pub struct Machine {
    pub image: Image,
    pub policy: String,
    pub slot_mib: u64,
}
impl Machine {
    pub fn isolation(&self) -> &str {
        match self.image.tools.as_deref() {
            Some(role @ ("container" | "gvisor")) => role,
            _ => "microvm",
        }
    }

    pub fn accepts(&self, s: &Slot) -> bool {
        self.policy == s.policy && self.slot_mib == s.reserved_mib && self.image.vcpus == s.vcpus
    }

    pub fn network(&self) -> &str {
        self.image
            .network
            .as_ref()
            .map_or("none", |p| p.name.as_str())
    }

    pub fn permitted(&self, who: &Identity) -> bool {
        self.image.network.is_none() || who.networks.iter().any(|n| n == self.network())
    }

    fn matches(&self, profile: &Profile) -> bool {
        (!self.image.hvf_managed() || profile.sharing == "exclusive")
            && self.image.digest == profile.image
            && self.image.vcpus == profile.vcpus
            && self.image.guest_memory_mib == profile.guest_memory_mib
            && profile.network == self.network()
    }
}

pub struct Catalog {
    pub primary: Machine,
    others: Vec<Machine>,
}

impl Catalog {
    pub fn load(
        image: Image,
        slot_mib: u64,
        path: Option<&Path>,
        cgroup: Option<&Path>,
        pool: Pool,
        idle_s: u32,
    ) -> Result<Self> {
        vm::check_arch(&image.dir, &image.arch)?;
        let binary = vm::checksum(&env::current_exe()?)?;
        let make = |image: Image, slot_mib| -> Result<Machine> {
            let policy = hex::encode(Sha256::digest(serde_json::to_vec(&(
                &image, &binary, slot_mib, cgroup, pool, idle_s,
            ))?));
            Ok(Machine {
                image,
                policy,
                slot_mib,
            })
        };
        let mut catalog = Catalog {
            primary: make(image, slot_mib)?,
            others: vec![],
        };
        if let Some(path) = path {
            let meta = fs::metadata(path)?;
            ensure!(
                meta.is_file() && meta.len() <= 65536,
                "expected a regular profiles file up to 64 KiB"
            );
            let entries: Vec<Entry> = serde_json::from_slice(&fs::read(path)?)?;
            ensure!(entries.len() <= 31, "at most 31 additional profiles");
            for entry in entries {
                let Entry {
                    image_dir,
                    image_digest,
                    vcpus,
                    guest_memory_mib,
                    slot_memory_mib,
                    network,
                    tools,
                } = entry;
                ensure!(
                    image_dir.is_absolute(),
                    "expected an absolute image directory"
                );
                ensure!(
                    (1..=16).contains(&vcpus)
                        && (512..=65536).contains(&guest_memory_mib)
                        && (u64::from(guest_memory_mib) + 128..=131072).contains(&slot_memory_mib),
                    "invalid profile size or missing VMM reserve"
                );
                let dir = image_dir.canonicalize()?;
                vm::check_arch(&dir, &catalog.primary.image.arch)?;
                let digest = vm::image_id(&dir)?;
                ensure!(digest == image_digest, "profile digest mismatch");
                match tools.as_deref() {
                    Some("browser") => ensure!(
                        guest_memory_mib >= 2048
                            && network.as_ref().is_some_and(|p| !p.ingress.is_empty()),
                        "browser requires at least 2048 MiB and a private inbound port"
                    ),
                    Some("desktop") => ensure!(
                        guest_memory_mib >= 1024,
                        "desktop requires at least 1024 MiB"
                    ),
                    Some("container" | "gvisor") => ensure!(
                        guest_memory_mib >= 1024 && network.is_none(),
                        "nested isolation requires an offline guest with at least 1024 MiB"
                    ),
                    Some(_) => anyhow::bail!("unknown guest tools"),
                    None => (),
                }
                if let Some(policy) = &network {
                    ensure!(
                        catalog
                            .all()
                            .filter_map(|m| m.image.network.as_ref())
                            .all(|p| p.name != policy.name || p == policy),
                        "conflicting network definitions"
                    );
                }
                ensure!(
                    !catalog.all().any(|m| {
                        m.image.digest == digest
                            && m.network() == network.as_ref().map_or("none", |p| p.name.as_str())
                            && m.image.vcpus == vcpus
                            && m.image.guest_memory_mib == guest_memory_mib
                    }),
                    "duplicate profile"
                );
                let image = Image {
                    network,
                    tools,
                    dir,
                    digest,
                    vcpus,
                    guest_memory_mib,
                    ..catalog.primary.image.clone()
                };
                catalog.others.push(make(image, slot_memory_mib)?);
            }
        }
        Ok(catalog)
    }

    pub fn all(&self) -> impl Iterator<Item = &Machine> {
        std::iter::once(&self.primary).chain(&self.others)
    }

    pub fn select(&self, profile: &Profile) -> wire::Result<&Machine> {
        self.all()
            .find(|m| m.matches(profile))
            .ok_or_else(|| Error::new("IsolationUnavailable", "unsupported profile or image"))
    }

    pub fn for_slot(&self, slot: &Slot) -> Option<&Machine> {
        self.all().find(|m| m.accepts(slot))
    }

    pub fn authorize(&self, slot: &Slot, who: &Identity) -> wire::Result<&Machine> {
        if !who.allow_resource_policy && slot.resources != Default::default() {
            return Err(Error::denied());
        }
        self.for_slot(slot)
            .filter(|m| m.permitted(who))
            .ok_or_else(Error::denied)
    }

    pub fn describe(&self, identity: Option<&Identity>) -> Vec<Value> {
        self.all().filter(|m|identity.is_none_or(|who| m.permitted(who))).map(|m| {
            let mut out = json!({"image":m.image.digest, "arch":m.image.arch, "vcpus":m.image.vcpus,
                "guest_memory_mib":m.image.guest_memory_mib, "slot_memory_mib":m.slot_mib,
                "isolation":m.isolation(), "sharing":"exclusive", "network":m.network()});
            if let Some(role)=&m.image.tools {
                out["tools"]=json!(role);
            }
            if let Some(p) = &m.image.network {
                out["routes"] = p.public();
            }
            if identity.is_none() {
                out["policy"] = json!(&m.policy);
            }
            out
        }).collect()
    }
}

/// The same ledger snapshot drives all three limits. Retiring and resetting
/// slots remain reservations. Projected removals only guide eviction decisions.
#[derive(Clone, Copy, Debug, Default)]
pub struct Used {
    pub slots: usize,
    pub vcpus: u64,
    pub mib: u64,
}
impl Used {
    pub fn total(slots: &[Slot]) -> Self {
        Self {
            slots: slots.len(),
            vcpus: slots.iter().map(|s| u64::from(s.vcpus)).sum(),
            mib: slots.iter().map(|s| s.reserved_mib).sum(),
        }
    }
    pub fn subtract(&mut self, slot: &Slot) {
        self.slots -= 1;
        self.vcpus -= u64::from(slot.vcpus);
        self.mib -= slot.reserved_mib;
    }
}

impl Config {
    pub fn free(&self, machine: &Machine, used: Used) -> usize {
        self.slots
            .saturating_sub(used.slots)
            .min(
                (self.host_vcpus.saturating_sub(used.vcpus) / u64::from(machine.image.vcpus))
                    as usize,
            )
            .min((self.host_mib.saturating_sub(used.mib) / machine.slot_mib) as usize)
    }
}

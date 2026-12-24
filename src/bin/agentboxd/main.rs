mod admission;
mod api;
mod artifacts;
mod catalog;
mod config;
mod guard;
mod host;
mod inspect;
mod job;
mod limits;
#[cfg(target_os = "linux")]
mod linux;
mod metrics;
mod network;
mod pressure;
mod resources;
mod runtime;
mod server;
mod session;
mod shared;
mod shim;
mod stats;
mod store;
mod transfer;
mod validate;
mod vm;
mod volume;
mod workspace;

use clap::Parser;
use config::{Action, Cli, Identity, PoolAction};
use std::time::{SystemTime, UNIX_EPOCH};

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> anyhow::Result<()> {
    nix::sys::stat::umask(nix::sys::stat::Mode::from_bits_truncate(0o077));
    match Cli::parse().command {
        Action::Provision {
            state_dir,
            principal,
            out,
            global,
            allow_snapshot_reuse,
            networks,
            allow_resource_policy,
        } => config::provision(
            &state_dir,
            Identity {
                principal,
                global,
                snapshot: allow_snapshot_reuse,
                networks,
                allow_resource_policy,
            },
            &out,
        ),
        Action::Revoke {
            state_dir,
            token_file,
        } => config::revoke(&state_dir, &token_file),
        Action::PoolDrain { state_dir } => config::change_pool(&state_dir, PoolAction::Drain),
        Action::PoolPause { state_dir } => config::change_pool(&state_dir, PoolAction::Pause),
        Action::PoolResume { state_dir } => config::change_pool(&state_dir, PoolAction::Resume),
        Action::PoolStatus {
            state_dir,
            prometheus,
        } => {
            let status = inspect::pool_status(&state_dir)?;
            if prometheus {
                print!("{}", metrics::render(&status)?);
            } else {
                println!("{status}");
            }
            Ok(())
        }
        Action::Audit { state_dir, after } => store::print_audit(&state_dir, after),
        Action::Inspect { state_dir } => {
            println!("{}", inspect::inspect(&state_dir)?);
            Ok(())
        }
        Action::Doctor(options) => {
            let cfg = options.resolve()?;
            let memory = cfg.memory_headroom();
            println!(
                "{}",
                serde_json::json!({"image":cfg.catalog.primary.image.digest,"policy":cfg.catalog.primary.policy,"accel":cfg.catalog.primary.image.accel,
                "vmm_sha256":cfg.catalog.primary.image.qemu_sha256,
                "hvf_policy_sha256":cfg.catalog.primary.image.hvf_policy_hash(),
                "hvf_backend_sha256":cfg.catalog.primary.image.guarded.as_ref().map(|b|&b.sha256),
                "hvf_backend":cfg.catalog.primary.image.guarded.as_ref().map(|b|&b.report),
                "hvf_managed":cfg.catalog.primary.image.hvf_managed(),
                "apple_boot_seed":cfg.catalog.primary.image.apple_boot_seed(),
                "dev":cfg.catalog.primary.image.development(),"cgroups":cfg.cgroup.is_some(),
                "global":cfg.pool_admitting() && !inspect::reset_blocked(&cfg.state)?,
                "pool_strategy":cfg.pool.strategy(),"warm_target":cfg.pool.target,
                "landlock_scoped":cfg.catalog.primary.image.scoped,
                "max_snapshot_resets":cfg.pool.max_resets,
                "min_free_mib":cfg.min_free_mib,"min_free_inodes":cfg.min_free_inodes(),
                "artifact_budget_bytes": cfg.artifact_budget_bytes,
                "workspace_budget_bytes": cfg.workspace_budget_bytes,
                "volume_budget_bytes": cfg.volume_budget_bytes,
                "storage_pressure":cfg.storage_pressure()?,
                "memory_pressure":memory.blocked(),"memory_available_mib":memory.available,
                "min_available_memory_mib":memory.threshold,
                "profiles":cfg.catalog.describe(None), "host_vcpus":cfg.host_vcpus, "host_memory_mib":cfg.host_mib,
                "capacity":cfg.slots,"slot_memory_mib":cfg.catalog.primary.slot_mib})
            );
            Ok(())
        }
        Action::Serve(options) => server::serve(options.resolve()?).await,
        Action::Guard => guard::serve().await,
        Action::Shim => {
            use std::os::unix::fs::MetadataExt;
            let lock = std::fs::File::open("alive.lock")?;
            lock.try_lock()?;
            anyhow::ensure!(lock.metadata()?.nlink() == 1, "reservation gone");
            let boot: shim::Boot = serde_json::from_reader(std::io::stdin())?;
            shim::serve(boot).await
        }
    }
}

#[cfg(test)]
mod tests;

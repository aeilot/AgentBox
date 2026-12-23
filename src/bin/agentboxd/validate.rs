use super::config::{Config, Identity};
use agentbox::protocol::{self as wire, Command::*, Error, Reuse, Warm};
use std::collections::HashSet;

fn check(valid: bool, field: &str) -> wire::Result<()> {
    if valid {
        Ok(())
    } else {
        Err(Error::invalid(format!("invalid {field}")))
    }
}
pub fn label(s: &str) -> wire::Result<()> {
    check(
        !s.is_empty()
            && s.len() <= 96
            && s.bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"_-.".contains(&c)),
        "name",
    )
}
pub fn handle(s: &str) -> wire::Result<()> {
    check(
        s.len() == 32 && s.bytes().all(|c| c.is_ascii_hexdigit()),
        "handle",
    )
}
pub fn key(s: &str) -> wire::Result<()> {
    check(
        !s.is_empty() && s.len() <= 128 && s.bytes().all(|c| c.is_ascii_graphic()),
        "request ID",
    )
}
fn budget(cpu: u32, memory: u64) -> wire::Result<()> {
    check(
        (1..=4096).contains(&cpu) && (1..=16_777_216).contains(&memory),
        "budget",
    )
}

pub fn command(argv: &[String], context: &wire::ExecOptions) -> wire::Result<()> {
    check(
        !argv.is_empty()
            && argv.len() <= 256
            && !argv[0].is_empty()
            && !argv.iter().any(|s| s.contains('\0')),
        "argv",
    )?;
    if let Some(cwd) = &context.cwd {
        let mut parts = cwd.split('/');
        check(
            cwd.len() <= 4095
                && parts.next() == Some("")
                && parts.next() == Some("workspace")
                && parts
                    .all(|p| !matches!(p, "" | "." | "..") && p.len() <= 255 && !p.contains('\0')),
            "cwd",
        )?;
    }
    check(context.env.len() <= 32, "environment")?;
    let mut bytes = 0;
    for (key, value) in &context.env {
        check(
            (1..=64).contains(&key.len())
                && !key.as_bytes()[0].is_ascii_digit()
                && key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
                && !matches!(key.as_str(), "HOME" | "PWD" | "OLDPWD" | "LANG")
                && !["AGENTBOX_", "LD_", "DYLD_", "PYTHON", "LC_"]
                    .iter()
                    .any(|prefix| key.starts_with(prefix))
                && value.len() <= 4096
                && !value.contains('\0'),
            "environment",
        )?;
        bytes += key.len() + value.len() + 2;
    }
    check(bytes <= 16 * 1024, "environment size")?;
    let encoded = if context.is_empty() {
        serde_json::to_vec(argv)
    } else {
        serde_json::to_vec(&(argv, context))
    };
    check(
        encoded.is_ok_and(|v| v.len() <= wire::MAX_COMMAND),
        "command size",
    )
}

pub fn request(
    cfg: &Config,
    identity: &Identity,
    r: &wire::Request,
    context: &wire::ExecOptions,
) -> wire::Result<()> {
    check(r.v == wire::VERSION, "protocol version")?;
    if !r.command.readonly() {
        key(r.id.as_deref().unwrap_or_default())?;
    }
    if !matches!(r.command, Create { .. } | Info | Groups) {
        handle(r.command.scope())?;
    }
    match &r.command {
        Create {
            name,
            cpu,
            memory_mib,
        } => {
            label(name)?;
            budget(*cpu, *memory_mib)?;
        }
        Resize {
            cpu,
            memory_mib,
            version,
            ..
        } => {
            check(
                (cpu.is_some() || memory_mib.is_some())
                    && *version > 0
                    && *version < i64::MAX as u64,
                "resize",
            )?;
            budget(cpu.unwrap_or(1), memory_mib.unwrap_or(1))?;
        }
        Spawn {
            profile,
            names,
            warm,
            lease_s,
            timeout_s,
            ..
        } => {
            validate_profile(cfg, identity, profile, *warm)?;
            check(
                !names.is_empty()
                    && names.len() <= 16
                    && names.iter().collect::<HashSet<_>>().len() == names.len(),
                "batch",
            )?;
            for name in names {
                label(name)?;
            }
            check(
                (1..=3600).contains(lease_s) && (1..=300).contains(timeout_s),
                "lease/timeout",
            )?;
        }
        Prewarm { profile, count, .. } => {
            validate_profile(cfg, identity, profile, Warm::Required)?;
            check((1..=16).contains(count), "prewarm count")?;
        }
        Stop { group, .. } => handle(group)?,
        Exec {
            group,
            argv,
            timeout_s,
            ..
        } => {
            handle(group)?;
            check((1..=3600).contains(timeout_s), "timeout")?;
            command(argv, context)?;
        }
        Reclaimed {
            batch, timeout_s, ..
        } => {
            key(batch)?;
            check(*timeout_s <= 300, "timeout")?;
        }
        Put { key: name, .. } | Get { key: name, .. } | Remove { key: name, .. } => label(name)?,
        _ => (),
    }
    Ok(())
}
pub fn validate_profile(
    cfg: &Config,
    identity: &Identity,
    profile: &wire::Profile,
    warm: Warm,
) -> wire::Result<()> {
    let machine = cfg.catalog.select(profile)?;
    if (profile.isolation != machine.isolation() && profile.isolation != "auto")
        || !matches!(profile.sharing.as_str(), "exclusive" | "shared")
    {
        return Err(Error::new(
            "IsolationUnavailable",
            "unsupported profile or image",
        ));
    }
    if !machine.permitted(identity) {
        return Err(Error::denied());
    }
    if profile.sharing == "shared"
        && (profile.reuse != Reuse::None
            || profile.network != "none"
            || machine.image.tools.is_some())
    {
        return Err(Error::new(
            "IsolationUnavailable",
            "shared members require a private offline microVM",
        ));
    }
    if (profile.network != "none" || machine.image.tools.is_some()) && profile.reuse != Reuse::None
    {
        return Err(Error::new(
            "IsolationUnavailable",
            "profile requires a private lease",
        ));
    }
    match profile.reuse {
        Reuse::Global | Reuse::Fresh if !identity.allows(cfg.pool) || !cfg.pool_admitting() => {
            Err(Error::denied())
        }
        Reuse::Fresh if cfg.pool.max_resets != 0 => Err(Error::new(
            "IsolationUnavailable",
            "single-use global inventory required",
        )),
        Reuse::None if warm == Warm::Required => {
            Err(Error::invalid("warm pool requires explicit global reuse"))
        }
        _ => Ok(()),
    }
}

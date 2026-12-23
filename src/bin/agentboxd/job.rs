//! Admission and ownership checks for opt-in resumable commands. Only the
//! shim stores output or handles stdin. Polling never adds rows to the ledger.
use super::{
    config::Identity,
    runtime::Runtime,
    session,
    shim::Control,
    store::{self, Key},
    validate,
};
use agentbox::protocol::{Error, JobAction, JobCommand, JobInput, MAX_CHUNK, Response, id};
use anyhow::{Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::json;

fn window(rows: u16, cols: u16) -> Result<()> {
    ensure!(
        (1..=4096).contains(&rows) && (1..=4096).contains(&cols),
        Error::invalid("invalid terminal size")
    );
    Ok(())
}

fn validate(action: &JobAction) -> Result<()> {
    match action {
        JobAction::Start {
            argv,
            context,
            timeout_s,
            terminal,
            service,
        } => {
            validate::command(argv, context)?;
            ensure!(
                (1..=3600).contains(timeout_s),
                Error::invalid("invalid timeout")
            );
            if let Some(w) = terminal {
                ensure!(!service, Error::invalid("services use ordinary pipes"));
                window(w.rows, w.cols)?;
            }
        }
        JobAction::List => (),
        JobAction::Read { execution, .. } | JobAction::Claim { execution } => {
            validate::handle(execution)?
        }
        JobAction::Input {
            execution,
            writer,
            input,
            ..
        } => {
            validate::handle(execution)?;
            validate::handle(writer)?;
            match input {
                JobInput::Resize { rows, cols } => window(*rows, *cols)?,
                JobInput::Stdin { data } => ensure!(
                    STANDARD
                        .decode(data)
                        .is_ok_and(|b| (1..=MAX_CHUNK).contains(&b.len())),
                    Error::invalid("invalid input size")
                ),
                JobInput::Signal { number } => ensure!(
                    matches!(number, 1 | 2 | 3 | 9 | 10 | 12 | 15 | 18 | 19),
                    Error::invalid("unsupported signal")
                ),
                _ => (),
            }
        }
    }
    Ok(())
}

impl Runtime {
    pub async fn job_command(
        &self,
        who: &Identity,
        command: JobCommand,
        request_id: &str,
    ) -> Result<Response> {
        let JobCommand::Job {
            group,
            agent,
            action,
        } = command;
        validate::handle(&group)?;
        validate::handle(&agent)?;
        validate(&action)?;
        let fresh = id();
        let start = matches!(action, JobAction::Start { .. });
        let key = if start || matches!(action, JobAction::Claim { .. }) {
            validate::key(request_id)?;
            Some(Key::group(
                &who.principal,
                &agent,
                request_id,
                &(&group, &agent, &action),
            )?)
        } else {
            None
        };
        let guard = self.db.write(|db| {
            store::group(db, &who.principal, &group, true)?;
            let lease = session::resolve(db, &group, &agent)?;
            let slot = store::current(db, &group, &lease)?;
            let machine = self.cfg.catalog.authorize(&slot, who)?;
            ensure!(
                !slot.pooled && machine.isolation() == "microvm",
                Error::new("IsolationUnavailable", "jobs require a current private VM")
            );
            if let Some(k) = &key {
                if let Some(cached) = k.cached(db)? {
                    return Ok(Err(cached));
                }
                ensure!(
                    !self.cfg.storage_pressure()?,
                    Error::new("StoragePressure", "host storage below watermark")
                );
                k.begin(db)?;
                if start {
                    store::audit(
                        db,
                        "exec",
                        json!({"group":group,"agent":lease,"execution":fresh,"detachable":true}),
                    )?;
                }
            }
            Ok(Ok(slot))
        })?;
        let slot = match guard {
            Ok(slot) => slot,
            Err(reply) => return Ok(reply),
        };
        let response = self
            .cfg
            .rpc(
                &slot,
                Control::Job {
                    lease: agent.clone(),
                    action,
                    fresh,
                },
            )
            .await
            .map_err(|_| Error::unknown())?
            .job
            .ok_or_else(Error::unknown)?;
        // Changes of ownership during the RPC fence even an already buffered reply.
        self.db.read(|db| {
            let lease = session::resolve(db, &group, &agent)?;
            ensure!(
                store::current(db, &group, &lease)?.id == slot.id,
                Error::stale()
            );
            Ok(())
        })?;
        if let Some(key) = key {
            self.db.write(|db| key.finish(db, &response))?;
        }
        Ok(response)
    }
}

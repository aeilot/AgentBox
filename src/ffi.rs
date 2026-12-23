//! Synchronous, single-threaded C adapter. The pointer and ownership contract
//! lives in sdk/c/agentbox.h. Rust never retains caller buffers beyond a call.
use crate::{Agent, Client, Completed, Error, ExecOptions, Group, Profile, Result, request_id};
use std::{
    ffi::{CStr, CString, c_char},
    panic::{AssertUnwindSafe, catch_unwind},
    ptr,
    rc::Rc,
    slice,
    time::Duration,
};
use tokio::runtime::{Builder, Runtime};

#[repr(C)]
pub struct Status {
    code: [u8; 48],
    message: [u8; 192],
}

fn field<const N: usize>(value: &str) -> [u8; N] {
    let mut out = [0; N];
    let mut end = value.len().min(N - 1);
    while !value.is_char_boundary(end) {
        end -= 1;
    }
    out[..end].copy_from_slice(&value.as_bytes()[..end]);
    out
}

fn boundary(call: impl FnOnce() -> Result<()>) -> Status {
    match catch_unwind(AssertUnwindSafe(call)).unwrap_or_else(|_| Err(Error::unknown())) {
        Ok(()) => Status {
            code: [0; 48],
            message: [0; 192],
        },
        Err(e) => Status {
            code: field(&e.code),
            message: field(&e.message),
        },
    }
}

fn required<T>(value: Option<T>) -> Result<T> {
    value.ok_or_else(|| Error::invalid("missing pointer"))
}

fn slot<T>(out: Option<&mut *mut T>) -> Result<&mut *mut T> {
    let out = required(out)?;
    if !out.is_null() {
        return Err(Error::invalid("use an empty output slot"));
    }
    Ok(out)
}

// SAFETY: the caller supplies a valid NUL-terminated string for this call.
unsafe fn text<'a>(p: *const c_char) -> Result<&'a str> {
    if p.is_null() {
        return Err(Error::invalid("missing string"));
    }
    unsafe { CStr::from_ptr(p) }
        .to_str()
        .map_err(|_| Error::invalid("expected UTF-8"))
}
unsafe fn key(p: *const c_char) -> Result<String> {
    if p.is_null() {
        Ok(request_id())
    } else {
        Ok(unsafe { text(p) }?.to_owned())
    }
}

unsafe fn items<'a, T>(p: *const T, n: usize, max: usize) -> Result<&'a [T]> {
    if n == 0 {
        return Ok(&[]);
    }
    if p.is_null() || n > max || n > isize::MAX as usize / size_of::<T>() {
        return Err(Error::invalid("invalid input array"));
    }
    // SAFETY: non-null C arrays must contain n initialized elements.
    Ok(unsafe { slice::from_raw_parts(p, n) })
}

fn id(s: &str) -> Result<CString> {
    CString::new(s).map_err(|_| Error::unknown())
}
fn number(value: &serde_json::Value) -> Result<u64> {
    value.as_u64().ok_or_else(Error::unknown)
}
fn count(value: &serde_json::Value) -> Result<u32> {
    number(value)?.try_into().map_err(|_| Error::unknown())
}

pub struct Local {
    client: Client,
    rt: Rc<Runtime>,
}
pub struct Project {
    group: Group,
    id: CString,
    rt: Rc<Runtime>,
}
pub struct Handle {
    agent: Agent,
    id: CString,
    batch: CString,
    rt: Rc<Runtime>,
}

impl Local {
    fn project(&self, group: Group) -> Result<*mut Project> {
        Ok(Box::into_raw(Box::new(Project {
            id: id(&group.id)?,
            group,
            rt: self.rt.clone(),
        })))
    }
}
impl Project {
    fn handle(&self, agent: Agent) -> Result<*mut Handle> {
        Ok(Box::into_raw(Box::new(Handle {
            id: id(&agent.id)?,
            batch: id(&agent.batch_id)?,
            agent,
            rt: self.rt.clone(),
        })))
    }
}

#[repr(C)]
pub struct Stats {
    version: u64,
    reserved_bytes: u64,
    leased: u32,
}
#[repr(C)]
pub struct Receipt {
    destroyed: u32,
    reset_verified: u32,
}

#[unsafe(no_mangle)]
pub extern "C" fn abx_client_from_env(out: Option<&mut *mut Local>) -> Status {
    boundary(|| {
        let out = slot(out)?;
        let client = Client::from_env()?;
        let rt = Builder::new_current_thread()
            .enable_all()
            .build()
            .map_err(|_| Error::internal())?;
        *out = Box::into_raw(Box::new(Local {
            client,
            rt: Rc::new(rt),
        }));
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_group_create(
    local: Option<&Local>,
    name: *const c_char,
    cpu: u32,
    mib: u64,
    request: *const c_char,
    out: Option<&mut *mut Project>,
) -> Status {
    boundary(|| {
        let (local, out) = (required(local)?, slot(out)?);
        let (name, key) = unsafe { (text(name)?, key(request)?) };
        *out = local.project(
            local
                .rt
                .block_on(local.client.create(name, cpu, mib, &key))?,
        )?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_group_open(
    local: Option<&Local>,
    gid: *const c_char,
    out: Option<&mut *mut Project>,
) -> Status {
    boundary(|| {
        let (local, out) = (required(local)?, slot(out)?);
        *out = local.project(
            local
                .rt
                .block_on(local.client.open(unsafe { text(gid) }?))?,
        )?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn abx_group_stats(project: Option<&Project>, out: Option<&mut Stats>) -> Status {
    boundary(|| {
        let (p, out) = (required(project)?, required(out)?);
        let stats = p.rt.block_on(p.group.stats())?;
        *out = Stats {
            version: number(&stats["config"]["version"])?,
            reserved_bytes: number(&stats["usage"]["reserved_bytes"])?,
            leased: count(&stats["leases"]["leased"])?,
        };
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_group_resize(
    project: Option<&Project>,
    cpu: u32,
    mib: u64,
    version: u64,
    request: *const c_char,
) -> Status {
    boundary(|| {
        let p = required(project)?;
        p.rt.block_on(
            p.group
                .resize(Some(cpu), Some(mib), version, &unsafe { key(request) }?),
        )?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_group_delete(
    project: Option<&Project>,
    force: u8,
    request: *const c_char,
) -> Status {
    boundary(|| {
        let p = required(project)?;
        if force > 1 {
            return Err(Error::invalid("force must be zero or one"));
        }
        p.rt.block_on(p.group.delete(force == 1, &unsafe { key(request) }?))?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_group_spawn(
    project: Option<&Project>,
    name: *const c_char,
    image: *const c_char,
    lease: u32,
    request: *const c_char,
    out: Option<&mut *mut Handle>,
) -> Status {
    boundary(|| {
        let (p, out) = (required(project)?, slot(out)?);
        let (name, image, key) = unsafe { (text(name)?, text(image)?, key(request)?) };
        *out =
            p.handle(p.rt.block_on(p.group.spawn(name, Profile::microvm(image), lease, &key))?)?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_group_agent(
    project: Option<&Project>,
    agent: *const c_char,
    out: Option<&mut *mut Handle>,
) -> Status {
    boundary(|| {
        let (p, out) = (required(project)?, slot(out)?);
        *out = p.handle(p.rt.block_on(p.group.agent(unsafe { text(agent) }?))?)?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_group_wait_reclaimed(
    project: Option<&Project>,
    batch: *const c_char,
    seconds: u32,
    out: Option<&mut Receipt>,
) -> Status {
    boundary(|| {
        let (p, out) = (required(project)?, required(out)?);
        let report =
            p.rt.block_on(p.group.wait_reclaimed(unsafe { text(batch) }?, seconds))?;
        *out = Receipt {
            destroyed: count(&report["destroyed"])?,
            reset_verified: count(&report["reset_verified"])?,
        };
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_agent_stop(handle: Option<&Handle>, request: *const c_char) -> Status {
    boundary(|| {
        let h = required(handle)?;
        h.rt.block_on(h.agent.stop(&unsafe { key(request) }?))?;
        Ok(())
    })
}

#[repr(C)]
pub struct Binding {
    name: *const c_char,
    value: *const c_char,
}
#[repr(C)]
pub struct Command {
    argc: usize,
    argv: *const *const c_char,
    input: *const u8,
    input_len: usize,
    cwd: *const c_char,
    env: *const Binding,
    env_len: usize,
    timeout_s: u32,
    request_id: *const c_char,
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn abx_agent_run(
    handle: Option<&Handle>,
    command: Option<&Command>,
    out: Option<&mut *mut Completed>,
) -> Status {
    boundary(|| {
        let (h, c, out) = (required(handle)?, required(command)?, slot(out)?);
        let mut context = ExecOptions::default();
        // The call is synchronous. All borrowed memory stays valid until block_on returns.
        let (argv, input, key) = unsafe {
            if !c.cwd.is_null() {
                context.cwd = Some(text(c.cwd)?.to_owned())
            }
            for item in items(c.env, c.env_len, 32)? {
                let name = text(item.name)?.to_owned();
                if context
                    .env
                    .insert(name, text(item.value)?.to_owned())
                    .is_some()
                {
                    return Err(Error::invalid("duplicate environment key"));
                }
            }
            let argv = items(c.argv, c.argc, 256)?
                .iter()
                .map(|&arg| text(arg))
                .collect::<Result<Vec<_>>>()?;
            (
                argv,
                items(c.input, c.input_len, usize::MAX)?,
                key(c.request_id)?,
            )
        };
        let seconds = if c.timeout_s == 0 { 60 } else { c.timeout_s };
        let completed = h.rt.block_on(async {
            let execution = h.agent.exec_with(&argv, seconds, &key, context).await?;
            let deadline = Duration::from_secs(u64::from(seconds) + 10);
            tokio::time::timeout(deadline, execution.communicate(input))
                .await
                .map_err(|_| Error::unknown())?
        })?;
        *out = Box::into_raw(Box::new(completed));
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn abx_group_id(p: Option<&Project>) -> *const c_char {
    p.map_or(ptr::null(), |p| p.id.as_ptr())
}
#[unsafe(no_mangle)]
pub extern "C" fn abx_agent_id(h: Option<&Handle>) -> *const c_char {
    h.map_or(ptr::null(), |h| h.id.as_ptr())
}
#[unsafe(no_mangle)]
pub extern "C" fn abx_agent_batch(h: Option<&Handle>) -> *const c_char {
    h.map_or(ptr::null(), |h| h.batch.as_ptr())
}
#[unsafe(no_mangle)]
pub extern "C" fn abx_output_code(o: Option<&Completed>) -> i32 {
    o.map_or(-1, |o| o.code)
}

#[repr(C)]
pub struct Bytes {
    data: *const u8,
    len: usize,
}
impl Bytes {
    fn borrow(bytes: &[u8]) -> Self {
        Self {
            data: if bytes.is_empty() {
                ptr::null()
            } else {
                bytes.as_ptr()
            },
            len: bytes.len(),
        }
    }
}
#[unsafe(no_mangle)]
pub extern "C" fn abx_output_stdout(o: Option<&Completed>) -> Bytes {
    Bytes::borrow(o.map_or(&[], |o| o.stdout.as_slice()))
}
#[unsafe(no_mangle)]
pub extern "C" fn abx_output_stderr(o: Option<&Completed>) -> Bytes {
    Bytes::borrow(o.map_or(&[], |o| o.stderr.as_slice()))
}

macro_rules! release {
    ($name:ident,$ty:ty) => {
        #[unsafe(no_mangle)]
        pub unsafe extern "C" fn $name(value: *mut $ty) {
            if !value.is_null() {
                // SAFETY: only the matching allocation returned by this adapter,
                // at most once. No Rust unwinding passes through a C frame.
                let _ = catch_unwind(AssertUnwindSafe(|| drop(unsafe { Box::from_raw(value) })));
            }
        }
    };
}
release!(abx_output_free, Completed);
release!(abx_agent_free, Handle);
release!(abx_group_free, Project);
release!(abx_client_free, Local);

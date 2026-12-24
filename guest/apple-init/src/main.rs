//! Built only for a Linux arm64 guest. Host tests exercise the portable wire layer.
#[cfg(target_os = "linux")]
mod boot;
#[cfg(target_os = "linux")]
mod channel;
#[cfg(target_os = "linux")]
mod child;
#[cfg(target_os = "linux")]
mod supervise;

#[cfg(target_os = "linux")]
fn main() -> anyhow::Result<()> {
    let layer = boot::setup()?;
    let mut port = channel::Channel::open()?;
    let epoch = boot::authorize(&mut port, layer)?;
    supervise::run(port, epoch)
}

#[cfg(not(target_os = "linux"))]
fn main() {
    panic!("requires a Linux guest");
}

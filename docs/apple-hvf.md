# Run AgentBox with GuardedHVF

[GuardedHVF](https://github.com/aeilot/GuardedHVF) launches a pinned [QEMU arm64 virt machine](https://www.qemu.org/docs/master/system/arm/virt.html) with [Hypervisor.framework](https://developer.apple.com/documentation/hypervisor). AgentBox remains responsible for the Group SDK, credentials, host inventory, leases, recovery and accounting. The [native VZ and Containerization workers](../apple/README.md) are separate choices. The daemon never falls back between accelerators.

**Use `--hvf-managed` on a dedicated Apple Silicon Mac.** This profile accepts only the pinned primary offline image, one vCPU, 512 MiB guest memory and exclusive VMs. It permits prewarming and destroys the whole process after a lease. Shared execution, network profiles, same-process rollback and template restore are rejected. The operator and host software must be trusted. See [short-test evidence](evidence/apple-guarded/README.md).

## What gets approved

```mermaid
flowchart LR
  O[Operator pins] --> D[agentboxd]
  G[Group SDK] --> D
  D -->|check-v1| P[Disposable probes]
  D -->|reserve capacity| S[Slot shim]
  S -->|launch-v1| H[GuardedHVF]
  H -->|measure and confine, then exec| V[Paused QEMU with HVF]
  S <-->|private QMP and data sockets| V
  S -->|verified readiness| I[Host inventory]
  I -->|exclusive lease| A[Group]
  A -->|release| X[Destroy, reap and settle]
  X -->|replenish from approved inputs| D
```

GuardedHVF uses the native Seatbelt interface. It has no `sandbox-exec` dependency. **The ABI is private.** The approved policy covers the macOS build, profile and system loader rules. Requalify after an OS, dependency or code update. Local code-signature checks do not establish publisher identity. The [backend threat model](https://github.com/aeilot/GuardedHVF/blob/main/SECURITY.md) lists trusted components and unsupported deployments.

AgentBox reports `hvf_managed=true`, `dev=false` and `enforced=false` in the SDK. Host reservation budgets, generation fencing, file checks and admission still apply. macOS has no Linux cgroup v2 CPU meter, delegated memory limits, Landlock or cgroup watchdog. The ledger records unmeasured CPU intervals as unknown. Clients that require enforced Linux KVM continue to reject this profile. Keep mutually untrusted tenants on separately qualified hosts.

## Build and qualify locally

Start in the AgentBox checkout. Install Rust 1.90+, CPython 3.12, LLVM lld, jq and a reviewed arm64 QEMU installation. The tested QEMU had only the hypervisor entitlement. Build the [native supervisor and layered guest](../apple/README.md#native-guest-supervisor) first. No Swift worker is required for GuardedHVF. The controller and launcher have independent Cargo lockfiles.

```sh
git clone https://github.com/aeilot/GuardedHVF.git ../GuardedHVF
git -C ../GuardedHVF checkout --detach 3ff5779ae87df07ca8b27b1aa3870799e2067aa6
cargo build --locked --release --manifest-path ../GuardedHVF/Cargo.toml
cargo build --locked --release --target-dir .build/boxlite-bench/target --bin agentboxd
export GUARDED_HVF="$(realpath ../GuardedHVF/target/release/guarded-hvf)"
qemu="$(realpath "$(command -v qemu-system-aarch64)")"
image="$(realpath .build/apple-native)"
daemon="$PWD/.build/boxlite-bench/target/release/agentboxd"
shasum -a 256 "$daemon" "$GUARDED_HVF"
env -i "$GUARDED_HVF" check-v1 "$qemu"
python3.12 -B ../GuardedHVF/tests/macos.py --backend "$GUARDED_HVF" "$image"
python3.12 -B tests/apple_managed.py --image-dir "$image" --runtime-layer
```

Use a private install directory owned by root or the service account. Other users must have no write access to the controller, launcher, guest, QEMU or libraries, including through ACLs, aliases and parent directories. Homebrew administrators count as trusted host operators. Stop admitting work and drain the host before replacing any of these files.

## Start a service

On a trusted staging machine, review the daemon, launcher and guest builds and verify the real boot. Distribute the approved digests separately from the artifacts. Place them in a read-only JSON file named by `APPROVAL`. Its keys are `daemon_sha256`, `backend_sha256`, `qemu_sha256`, `runtime_sha256`, `policy_sha256` and `image_digest`. Use lowercase hexadecimal digests, with a `sha256:` prefix only on `image_digest`. Take the QEMU, runtime and policy values from the reviewed `check-v1` report. The runtime identity includes its physical install paths.

Run the following with Bash or Zsh as a dedicated non-root user. Set `ABX_HOME` to a short private directory on the host and `APPROVAL` to the approved file. Use the absolute local paths from the build step. Keep the host socket and credentials private.

```bash
set -eu
umask 077
: "${ABX_HOME:?set a short private directory}" "${APPROVAL:?set an approved JSON file}"
mkdir -p "$ABX_HOME"
pin() { jq -er --arg key "$1" '.[$key] | strings | select(length > 0)' "$APPROVAL"; }
test "$(shasum -a 256 "$daemon" | cut -d ' ' -f1)" = "$(pin daemon_sha256)"
flags=(
  --state-dir "$ABX_HOME/state" --socket "$ABX_HOME/api"
  --accel hvf-guarded --hvf-managed --arch aarch64
  --image-dir "$image" --image-digest "$(pin image_digest)" --apple-runtime-layer
  --hvf-backend "$GUARDED_HVF" --hvf-backend-sha256 "$(pin backend_sha256)"
  --qemu "$qemu" --hvf-qemu-sha256 "$(pin qemu_sha256)"
  --hvf-runtime-sha256 "$(pin runtime_sha256)" --hvf-policy-sha256 "$(pin policy_sha256)"
  --max-slots 3 --host-memory-mib 2304 --warm-target 1
)
"$daemon" doctor "${flags[@]}"
"$daemon" provision --state-dir "$ABX_HOME/state" --principal project \
  --global --out "$ABX_HOME/project.token"
"$daemon" serve "${flags[@]}"
```

Provision a credential once. Later starts reuse the same state directory and credentials. The diskless profile requires its own approved guest digest and omits `--apple-runtime-layer`. Use `reuse="none"` for a new VM on demand or `reuse="fresh", warm="required"` for a prebooted, single-use VM. The host pays for ready inventory. The Group is charged only while bound. Uncertain teardown keeps capacity reserved.

## What happens at launch

1. The daemon authenticates the launcher before executing it. The [protocol-1 check](https://github.com/aeilot/GuardedHVF/blob/main/docs/protocol.md) checks host support, code signatures and QEMU entitlements. It exercises fresh and snapshot policies against disposable local fixtures. The daemon compares the bounded report with operator pins and incorporates the result in the slot policy.
2. For each VM the [shim adapter](../src/bin/agentboxd/vm/guarded.rs) rechecks the launcher and supplies a typed request and a read-only lifetime lock. The launcher measures QEMU, non-system Mach-O libraries, guest files and any initial working copy. The [default-deny policy](https://github.com/aeilot/GuardedHVF/blob/main/src/profile.sb) restricts the VMM to selected boot inputs, system services, measured libraries and two slot-local listeners. No tenant can supply flags or a profile.
3. The launcher emits an admission receipt before `exec`. The shim checks the PID and pins, both live socket peers, lifetime lock, QMP prelaunch status and block inventory. It requires either no block nodes or the exact approved file as a read-only childless node. Guest readiness, nonce, entropy, identity and clean-state checks follow. An admission receipt alone cannot authorize a lease.
4. A lost shim triggers private QMP shutdown and exit checks. A lost daemon can reconcile live shims on restart. The service does not signal a recycled numeric PID. Unresolved ownership blocks settlement. Recovery distinguishes a new macOS boot session from a daemon restart.

## Experimental snapshot mode

Use a separate test host and state directory. Replace `--hvf-managed` with `--dev --allow-snapshot-reuse`, grant the test credential both `--global` and `--allow-snapshot-reuse`, and request `reuse="global"`. A pre-tenant snapshot is taken before the first lease. Optional `--template-pool` also lets new slots restore a verified baseline for the same machine policy.

The guest boots with `init_on_free=1`. After a 50 ms quiet interval and confirmed pause, the shim creates a new private file. QMP initializes the unconnected qcow2 state node, saves the baseline and detaches it. GuardedHVF has no `qemu-img` dependency. The shim verifies the remaining block nodes and seals the baseline outside the VMM's grants. Each restore receives a fresh verified copy, using an APFS clone when available. Recheck all bytes, channel state, guest identity and entropy before advancing the generation. A failed reset quarantines the slot and closes the reuse gate.

This mode can retain VMM state between Groups. Keep it in one trust domain. Run [the short acceptance tests](../apple/README.md#end-to-end-tests) before enabling experiments. The production Linux contract and the v1.1 release archives are unchanged.

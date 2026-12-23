# Contributing to AgentBox

Start with the [product guide](docs/guide.md), the [trust boundary](SECURITY.md) and the [release record](docs/qualification.md). Keep changes focused on one observable behavior. Include a regression test for a bug, and document changes to the public contract.

## Build a checkout

Use Rust 1.90 or newer, a C compiler, Python 3.11 or newer, and curl. Linux with working KVM is the reference host. On a clean checkout these commands exercise the clients, daemon, migration patch and offline tests.

```sh
cargo build --locked
cargo build --locked --no-default-features --example hello
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
cargo test --locked --no-default-features --lib
python3 -m unittest discover -s tests -p 'test_*.py'
python3 tools/verify_migration.py
```

The migration check fetches the pinned BoxLite source. To supply it locally, pass `--upstream PATH`. The Python package builds with `python3 -m pip wheel --no-deps ./sdk/python`. Direct its output to an ignored directory when preparing releases.

## Exercise real VMs

Use a disposable Linux host with QEMU, `qemu-img`, KVM, systemd 254+, cgroup v2 and Landlock ABI 6+. Run as a non-root developer with access to the `kvm` group. The following command delegates a temporary cgroup subtree and runs the functional suite. Each service has a fresh state directory. The tests interrupt only their own daemons and workers.

```sh
python3 tools/build_guest.py
sudo systemd-run --wait --collect --pipe --uid="$(id -u)" \
  --property=SupplementaryGroups=kvm \
  --property=Delegate=yes --property=DelegateSubgroup=control \
  --working-directory="$PWD" /usr/bin/python3 deploy/delegated.py run \
  /usr/bin/python3 tests/run.py
```

Select a specific suite by replacing `tests/run.py` with `tests/clients.py`, `tests/cli.py`, `tests/pipeline.py` or `tests/recovery.py`. To rehearse the upgrade, substitute `tests/upgrade.py --previous-daemon /absolute/path/to/old/agentboxd --previous-image-dir /absolute/path/to/old/guest` with the 0.2 binary from [2ccd422](https://github.com/aeilot/AgentBox/tree/2ccd422a8f14ddc38e811fd726d3473847a3ffdc) or 1.0.0 and the matching protocol 4 guest. Add `--previous-sdk /absolute/path/to/v1/sdk/python` to run a 1.0.0 client against the new daemon. Use isolated test storage and never supply a live ledger.

On Apple Silicon, `python3 tests/clients.py --dev --accel hvf` can run trusted functional examples after building the native guest and installing QEMU. Development mode cannot demonstrate Linux enforcement. The [CI workflow](.github/workflows/ci.yml) checks the packaged service on Linux and keeps longer endurance jobs manual.

The Linux job also downloads the public 1.0.0 archive and Python wheel, checks their pinned hashes and rebuilds the previous guest offline. The upgrade test creates data on the old daemon, runs the released SDK against the new daemon and restores the original ledger in another directory. For a short lifecycle comparison see [latency measurements](docs/latency.md).

## Package the host

The release builder requires a clean Git checkout, `file`, the target Rust standard library, Rust documentation licenses and a musl C toolchain for the target. The published build uses Rust 1.98.0. The example is for a native x86-64 Linux host with `musl-tools`.

```sh
rustup toolchain install 1.98.0 --profile minimal --component rust-docs --target x86_64-unknown-linux-musl
export RUSTUP_TOOLCHAIN=1.98.0
export CC_x86_64_unknown_linux_musl=musl-gcc
export CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER=musl-gcc
cargo fetch --locked --target x86_64-unknown-linux-musl
python3 tools/package_release.py --arch x86_64
```

For AArch64, use the corresponding target, linker, C compiler and `--arch aarch64`. Verify the archive’s inner manifest, rebuild the guest, check the installer with an empty staging root and run the packaged executable on a real KVM host. Retain each architecture's build identity. A change to a locked guest package, kernel or protocol requires a new verified [digest](guest/digests.json).

## Assemble a release

Use a clean checkout of the tested commit. Place only the two tested Linux archives, the wheel and the Node tarball in `.build/dist`. Build the latter with `npm pack --ignore-scripts --pack-destination .build/dist ./sdk/node` and exercise the [native clients](docs/bindings.md#run-the-external-programs). Keep the CI job links and the scope of testing in the release notes.

On each dedicated Linux KVM test host, extract the archive under `.build/unpacked` and build the matching primary Guest under `.build/$(uname -m)`. Follow the [real VM prerequisites](#exercise-real-vms). The snapshot run belongs on a single-trust test host only. The x86-64 CI artifact also includes its two checked files under `evidence/`.

```sh
set -eu
arch=$(uname -m)
case "$arch" in
  x86_64) plan=ci45 ;;
  aarch64) plan=arm45 ;;
  *) exit 1 ;;
esac
daemon="$PWD/.build/unpacked/agentbox-1.1.0-linux-$arch/agentboxd"
mkdir -p .build/evidence
for mode in replace snapshot; do
  log=".build/evidence/$arch-$mode.jsonl"
  sudo systemd-run --quiet --wait --collect --pipe --uid="$(id -u)" \
    --property=SupplementaryGroups=kvm \
    --property=Delegate=yes --property=DelegateSubgroup=control \
    --working-directory="$PWD" /usr/bin/python3 -I deploy/delegated.py run \
    /usr/bin/python3 -u tests/endurance.py \
    --daemon "$daemon" --strategy "$mode" --seconds 45 --handoff-every 4 \
    --max-resets 3 --progress-s 15 >"$log"
  python3 tools/check_endurance.py "$log" --plan "$plan" --strategy "$mode" \
    --daemon "$daemon" --image-file ".build/$arch/digest"
done
```

Collect the four JSONL files in `.build/evidence` outside the release assets. Use `--evidence` to check both strategies on both architectures against the packaged daemon SHA-256, Guest pin and runtime version before writing checksums.

```sh
python3 tools/verify_release.py .build/dist --evidence .build/evidence --write-checksums
python3 tools/verify_release.py .build/dist --evidence .build/evidence
```

The first command creates `SHA256SUMS` once all four builds agree with the checkout and measurements. The second verifies the set, including the manifest. Repeat the second command on a fresh download of the five release assets, then compare its `SHA256SUMS` byte for byte with the original. For a download-only consistency check, omit `--evidence`. Verify the origin of the inputs separately. The measurements are short tests. Only an explicit operator decision should start an extended qualification run.

## Before submitting

- Preserve explicit isolation requests. A missing capability or uncertain reset must prevent a new lease.
- For resource changes, verify the charged owner through failure and recovery. Check CPU totals, quota release and the effect of replaying the same request key.
- For API changes, update both clients, test the CLI and run the README example. Keep the wire version distinct from the guest protocol and database schema.
- Report the exact checks run and disclose skipped combinations. Keep guest images, tokens, VM state, ledgers and raw tenant output out of Git and public issues.
- Keep adapted code and dependency notices intact. See [third-party terms](third_party/README.md).

Please use [private reporting](SECURITY.md#report-a-concern) for sensitive concerns.

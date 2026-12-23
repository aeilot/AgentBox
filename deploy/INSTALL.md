# Install AgentBox on Linux

Use a dedicated x86-64 or AArch64 host with working KVM, systemd 254+, unified cgroup v2, Python 3.11+ and a current QEMU system emulator. The host needs CPU, memory and process controllers, QEMU seccomp, and Landlock ABI 3 or newer. The optional pool needs ABI 6. Allow at least 2,304 MiB for three VM slots plus headroom for Linux, the daemon, files and concurrent builds.

Start with controlled applications and disposable data. Keep snapshot reuse off for the first deployment. This version has undergone internal functional isolation checks. Long-duration qualification and independent security review are still open.

## 1. Verify and build

Download the archive matching `uname -m`, the Python wheel and `SHA256SUMS` from [v1.1.0](https://github.com/aeilot/AgentBox/releases/tag/v1.1.0). The manifest lists both Linux architectures, the Python wheel and the optional Node.js package. Verify their origin before running any code. Start in a new directory with the files you need. Check each downloaded file as a normal user.

```sh
set -eu
host="agentbox-1.1.0-linux-$(uname -m)"
wheel=agentbox_runtime-1.1.0-py3-none-any.whl
node=agentbox-runtime-1.1.0.tgz
verify_asset() {
  test -f "$1"
  digest=$(awk -v file="$1" '$2 == file { count++; print $1 } END { if (count != 1) exit 1 }' SHA256SUMS)
  printf '%s  %s\n' "$digest" "$1" | sha256sum -c -
}
verify_asset "$host.tar.gz"
verify_asset "$wheel"
if test -f "$node"; then verify_asset "$node"; fi
python3 -m venv .venv
.venv/bin/python -m pip install --no-index "$wheel"
tar -xzf "$host.tar.gz"
cd "$host"
sha256sum -c --quiet SHA256SUMS
python3 tools/build_guest.py
```

The builder requires `curl` and access to the Alpine package mirror on the first build. It verifies locked packages and creates a local kernel and initramfs. The installer checks the combined image identity against the release. Do not edit the pinned digest to resolve a mismatch. Use `--offline --cache PATH` with a verified cache for offline installation. Configure [additional profiles](https://github.com/aeilot/AgentBox/blob/v1.1.0/docs/1.1.md#approve-additional-machine-profiles) separately.

For Node.js 20 or newer, install the verified file in an application project with `npm install --ignore-scripts /absolute/path/to/agentbox-runtime-1.1.0.tgz`. See the [bindings guide](https://github.com/aeilot/AgentBox/blob/v1.1.0/docs/bindings.md) for the API surface and the Go and C source builds.

## 2. Install the host

On Ubuntu with a supported kernel, install `qemu-system-x86` or `qemu-system-arm`, `qemu-utils`, `python3-venv` and `curl`. Check `/dev/kvm` and the `kvm` group first. Review the service user, installer, permissions and build output before using sudo. The input tree must be under the administrator's control.

```sh
test -c /dev/kvm
getent group kvm
sudo systemd-sysusers "$PWD/deploy/agentbox.sysusers.conf"
sudo /usr/bin/python3 -I deploy/install.py --image-dir ".build/$(uname -m)"
sudo /usr/bin/python3 -I deploy/install.py --image-dir ".build/$(uname -m)" --verify
sudo systemctl daemon-reload
sudo systemctl start agentbox.service
sudo systemctl status agentbox.service --no-pager
```

The installer stages files under `/usr/local/lib/agentbox/releases`, switches the `current` link and preserves `/etc/agentbox/host.env`. It does not enable services at boot. The initially empty configuration keeps the warm pool off. The unit loads the daemon and helper directly from `/usr/local/lib/agentbox/current`. It locates QEMU in system directories. No host executable is linked into a shared writable directory. Review any conflicting file or unmanaged installation separately. To rehearse the layout as a normal user, pass `--root` with an existing empty staging directory. This skips the target host and service checks.

## 3. Grant local access

The example uses one trusted local account. The service UID owns its state, including the credential registry. The application gets a separate private copy of its token. Choose a unique principal and destination for each client. Do not print the token, include it in environment variables or commit it.

```sh
sudo usermod -aG agentbox-clients "$(id -un)"
sudo -u agentbox /usr/local/lib/agentbox/current/agentboxd provision \
  --state-dir /var/lib/agentbox --principal demo --out /var/lib/agentbox/demo.key
install -d -m 700 "$HOME/.config/agentbox"
test ! -e "$HOME/.config/agentbox/demo.key"
sudo install -m 600 -o "$(id -u)" -g "$(id -g)" \
  /var/lib/agentbox/demo.key "$HOME/.config/agentbox/demo.key"
```

Start a fresh login session to load group membership. From the original download directory run the following.

```sh
export AGENTBOX_SOCKET=/run/agentbox/api.sock
export AGENTBOX_TOKEN_FILE="$HOME/.config/agentbox/demo.key"
.venv/bin/agentbox info
.venv/bin/agentbox run -- python3 -c 'print(6 * 7)'
sudo -u agentbox /usr/local/lib/agentbox/current/agentboxd inspect --state-dir /var/lib/agentbox
```

Expect `42`, a zero exit status and no remaining slots on this otherwise idle host. Check `dev=false`, `enforced=true` and `accel=kvm`. To withdraw this credential, run `sudo -u agentbox /usr/local/lib/agentbox/current/agentboxd revoke --state-dir /var/lib/agentbox --token-file /var/lib/agentbox/demo.key`. Removing just the application copy does not revoke it.

## Upgrades and recovery

1. Stop new application requests. Run `sudo -u agentbox /usr/local/lib/agentbox/current/agentboxd pool-drain --state-dir /var/lib/agentbox`. Finish pending project saves, stop private work, close all shared Agents and discard parked sessions. Confirm zero slots with `inspect`, then stop the service. Retain the previous release, its locally built images and the administrator configuration.
2. Save a verified offline copy. Use a private directory owned by the service account outside the state tree. Store the printed digest independently. This file contains application data, history and usage records. Treat it as confidential.
3. Build the matching Guest and update image pins. The 1.1 daemon requires Guest protocol 7, including for additional profiles. The public protocol stays at 1. Verify the files and install with `--switch` while stopped. Reload systemd, start the service and check state and capacity before admitting requests. First start migrates 0.2 (schema 2) or 1.0 (schema 3) to schema 7. Both older versions refuse the new ledger. Rebuild warm inventory only after checking the new configuration.
4. To roll back binaries, use the previous verified installer with `--switch` while stopped. For an incompatible schema, restore the corresponding offline backup into a **new** directory, preserve the failed state separately, and select the restored state before starting. Newer writes require separate reconciliation. Reissue credentials and confirm the pool is paused. Review the audit and storage totals before running `pool-resume`. Restore never overwrites an existing directory.

```sh
sudo install -d -o agentbox -g agentbox-clients -m 700 /var/backups/agentbox
sudo -u agentbox /usr/bin/python3 -I /usr/local/lib/agentbox/current/tools/backup_ledger.py save \
  --state-dir /var/lib/agentbox --out /var/backups/agentbox/before-upgrade.sqlite

# Recovery rehearsal only. Supply the verified hash and an unused destination.
sudo -u agentbox /usr/bin/python3 -I /usr/local/lib/agentbox/current/tools/backup_ledger.py restore \
  --backup /var/backups/agentbox/before-upgrade.sqlite --sha256 "$BACKUP_SHA256" \
  --state-dir /var/backups/agentbox/rehearsal
```

For the API, pool policy, monitoring and recovery procedures, see the [operator guide](https://github.com/aeilot/AgentBox/blob/v1.1.0/docs/guide.md). The host archive contains license notices in `licenses/` and `third_party/`. Build and test dependencies are included in the Cargo inventory. QEMU and generated guest files are not included.

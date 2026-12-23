# Install AgentBox on Linux

Use a dedicated x86-64 or AArch64 host with working KVM, systemd 254+, unified cgroup v2, Python 3.11+ and a current QEMU system emulator. The host needs CPU, memory and process controllers, QEMU seccomp, and Landlock ABI 3 or newer. The optional pool needs ABI 6. Allow at least 2,304 MiB for three VM slots plus headroom for Linux, the daemon, files and concurrent builds.

Start with controlled applications and disposable data. Keep snapshot reuse off for the first deployment. This version has undergone internal functional isolation checks. Long-duration qualification and independent security review are still open.

## 1. Verify and build

Download the archive matching `uname -m`, the Python wheel and `SHA256SUMS` from the [same release](https://github.com/aeilot/AgentBox/releases). Verify their origin before running any code. In a new directory containing those three files run the following as a normal user. Replace the version for a different release.

```sh
set -eu
host="agentbox-1.0.0-linux-$(uname -m)"
wheel=agentbox_runtime-1.0.0-py3-none-any.whl
test -f "$host.tar.gz" && test -f "$wheel"
sha256sum --check --ignore-missing SHA256SUMS
python3 -m venv .venv
.venv/bin/python -m pip install --no-index "$wheel"
tar -xzf "$host.tar.gz"
cd "$host"
sha256sum -c --quiet SHA256SUMS
python3 tools/build_guest.py
```

The builder requires `curl` and access to the Alpine package mirror on the first build. It verifies locked packages and creates a local kernel and initramfs. The installer checks the combined image identity against the release. Do not edit the pinned digest to resolve a mismatch. Use `--offline --cache PATH` with a verified cache for offline installation.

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

1. Stop new application requests. Run `sudo -u agentbox /usr/local/lib/agentbox/current/agentboxd pool-drain --state-dir /var/lib/agentbox`, wait for global and private work to finish, and check `inspect` for zero slots. Then stop the service. Retain the previous release, its locally built image and the administrator configuration.
2. Save a verified offline copy. Use a private directory owned by the service account outside the state tree. Store the printed digest independently. This file contains application data, history and usage records. Treat it as confidential.
3. Install the new archive using `--switch` after verifying it and building the image. Reload systemd, start the service and check the state before allowing requests. Schema 2 migrates to 3 on first start. A v0.2 daemon cannot open schema 3.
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

For the API, pool policy, monitoring and recovery procedures, see the [operator guide](https://github.com/aeilot/AgentBox/blob/main/docs/guide.md). The host archive contains license notices in `licenses/` and `third_party/`. Build and test dependencies are included in the Cargo inventory. QEMU and generated guest files are not included.

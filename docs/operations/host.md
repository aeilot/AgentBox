# 单机部署与操作

## 前提

- Linux x86_64 或 AArch64，原生 KVM，统一 cgroup v2，`cpu`、`memory` 和 `pids` 控制器，`memory.swap.max`、`memory.oom.group`、`cgroup.kill` 可用。宿主必须启用 Landlock ABI 3+。推荐使用专用机器和当前受支持的内核。
- QEMU 系统模拟器、`qemu-img`、内置 seccomp。验证过的 Linux 组合见[实测记录](../verification.md)。选择支持 `snapshot-save`、`snapshot-load` 和相应 QMP 作业接口的版本才能使用实验池。
- Rust 1.90+、C 编译器、Python 3.11+、curl。系统服务模板依赖 systemd 254+ 的 [DelegateSubgroup](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html#DelegateSubgroup=)。也可直接提供已有委托的空子树。
- 默认最多 3 台，每台 768 MiB 的宿主限额包含 512 MiB Guest RAM 和相关开销。默认池预算为 2304 MiB。额外预留操作系统、控制面、共享内存页和磁盘空间。该配置不为物理内存提供独占保留。请在目标机器上测量上界。

## 构建

```sh
cargo build --release --locked
cargo build --release --locked --no-default-features --example hello
python3 tools/build_guest.py
python3 -m venv .venv
.venv/bin/python -m pip install ./sdk/python
```

默认架构取当前机器。可追加 `--arch x86_64` 或 `--arch aarch64`。构建器只解包锁定文件，跳过包安装脚本。缓存放在 `.build/downloads`。使用 `--offline` 重建时仍会检查包摘要。镜像 ID 由内核和 initramfs 各自的 SHA-256 小写十六进制用一个英文冒号连接，再对这个字符串计算 SHA-256 并加 `sha256:` 前缀。

## 运行专用测试服务

以下示例要求当前用户已获得 KVM 访问权，并由系统管理员设置 `ABX_CGROUP_ROOT`。该目录应为本服务专用，父级已将所需控制器委托给服务账户。服务进程自身运行在兄弟叶节点中，两者共同祖先的 `cgroup.procs` 应允许服务账户迁移自己的进程。不要直接使用 `/sys/fs/cgroup`。

```sh
umask 077
mkdir -p .run
export AGENTBOX_SOCKET="$PWD/.run/api.sock"
export AGENTBOX_TOKEN_FILE="$PWD/.run/local.key"
DAEMON="$PWD/target/release/agentboxd"
IMAGE="$PWD/.build/$(uname -m)"
"$DAEMON" provision --state-dir .run/state --principal local --out "$AGENTBOX_TOKEN_FILE"
"$DAEMON" serve --state-dir .run/state --socket "$AGENTBOX_SOCKET" \
  --cgroup-root "$ABX_CGROUP_ROOT" --image-dir "$IMAGE" \
  --image-digest "$(cat "$IMAGE/digest")"
```

`serve` 在前台运行。可将同一组参数交给 `doctor` 检查配置并打印策略摘要。它不启动 VM，正式验收仍需执行命令。Unix socket 路径有长度限制，项目目录较深时请改用较短的服务私有目录。

另一个终端在仓库根目录执行以下命令。

```sh
export AGENTBOX_SOCKET="$PWD/.run/api.sock"
export AGENTBOX_TOKEN_FILE="$PWD/.run/local.key"
.venv/bin/python examples/hello.py
target/release/examples/hello
target/release/agentboxd inspect --state-dir .run/state
target/release/agentboxd audit --state-dir .run/state --after 0
```

客户端应校验可信镜像摘要。示例从本地受信服务查询，部署时可以直接固定预期值。`info()` 会返回 `dev`、`enforced`、`accel` 和该凭据的池权限。使用 `--dev --accel hvf` 的 Apple Silicon 开发机需将 `IMAGE` 指向 `.build/aarch64` 并移除 `--cgroup-root`。在其他缺少硬件加速的开发环境，仅用 `--dev --accel tcg` 执行可信示例。

## systemd 模板

仓库提供 [agentbox.service](../../deploy/agentbox.service) 和 [delegated.py](../../deploy/delegated.py)。以管理员身份安装前检查服务账户、目录和隔离策略。以下路径对应模板默认值。

| 位置 | 用途 |
| --- | --- |
| `/usr/local/bin/agentboxd` | 管理员所有，普通用户只读、可执行 |
| `/usr/local/lib/agentbox/delegated.py` | 管理员所有，普通用户可读 |
| `/opt/agentbox/guest/{kernel,initrd.gz}` | 独立可信构建的只读文件，服务账户可读 |
| `/etc/agentbox/host.env` | 管理员维护，写入 `AGENTBOX_IMAGE_DIGEST=sha256:…`。默认不设置 `AGENTBOX_POOL_FLAG` |
| `/etc/systemd/system/agentbox.service` | 复制模板后用 `systemd-analyze verify` 校验 |
| `/var/lib/agentbox` | 服务账户独占，0700，含账本、认证摘要、实例目录 |
| `/run/agentbox/api.sock` | 0660，客户端需有 `agentbox-clients` 组权限和有效令牌 |

为 `agentbox` 创建无登录服务用户，主组为 `agentbox-clients`，补充组为 `kvm`。客户账户只加入 `agentbox-clients`。不要让租户以服务 UID 登录。安装后运行 `systemctl daemon-reload` 和 `systemctl start agentbox`。模板的 Python 监督进程位于 `control`，为 `slots` 开启三个控制器。每个 `abx-<id>` 叶节点仅承载该 VM 的 shim 及其后代。

`agentboxd` 异常退出时，监督进程在同一服务内重启它，保留独立 shim。在一分钟内最多重试三次，之后由 systemd 按单元策略处理。**整个单元停止、监督进程死亡或机器重启都可能终止工作负载。** 单独的控制面崩溃恢复不能替代应用检查点。

同版本、配置不变时，可以用 `systemctl reload agentbox.service` 做计划内的控制面交接。监督进程仅替换 Daemon。已建立的命令流由 shim 保持，新请求在交接窗口可能短暂不可用。[重载命令](../../deploy/delegated.py)通过 pidfd 通知监督进程，在新 Daemon 完成启动对账、建立监听、核实进程身份后才成功返回。40 秒内无法确认会报错，先检查单元日志和账本，避免盲目重放命令。重载不会更新监督进程的环境变量，变更模板、镜像或二进制文件请走排空升级流程。

### 凭据

用服务身份执行 `agentboxd provision --state-dir /var/lib/agentbox --principal team-a --out /var/lib/agentbox/team-a.key`，随后由管理员把该文件安全交给目标用户，权限 0600。原始凭据只输出到新文件，验证表仅保存摘要、主体和池权限。相同主体的凭据能访问该主体全部项目。不同授权范围应采用不同主体。

`agentboxd revoke --state-dir /var/lib/agentbox --token-file /secure/path/team-a.key` 读取原始凭据以移除对应授权记录。若原始令牌已丢失，应检查受保护的 `credentials` 目录与发证记录，停服核对失效范围。撤销前已建立的通道不会因删除凭据自动断开。需要立即撤权时用同主体有效凭据执行 `agent.stop()` 或 `group.delete(force=True)`。无法确认归属时停止整个服务，保持状态目录完整。

### 仅在独立实验机上开启跨组复用

1. 为宿主设置 `AGENTBOX_POOL_FLAG=--allow-snapshot-reuse`，或直接在 `serve` 添加同名参数。
2. 分别为两个不同测试主体使用 `provision --global`。应用显式传入 `reuse="global"`。
3. 只有 A 提交预热请求。两组均使用 `warm="required"`，防止静默冷启动。按[迁移对照](../ai-pipeline.md)检查回执和宿主审计。

## 审计与恢复

- `inspect` 以只读事务检查 SQLite、外键、活跃租约、配额与创建销毁平衡。`reserved_mib = groups_mib + pool_mib`。`settled_cpu_us` 只包含已结算区间，`unknown_intervals` 表示计量不完整。这个命令不探测存活性，实例真实状态由在线控制面核对。
- `audit --after N` 输出私有 JSON Lines，`seq` 严格递增。按序列号向外归档，保留原始访问控制。日志中包含主体、请求 ID、物理实例和租约关联。不得转交租户。当前没有自动轮转，监控状态盘、WAL、快照与 inode 空间。
- `SIGTERM` 或 `SIGINT` 停止接收请求并尝试销毁所有 VM。`SIGUSR1` 仅让独立运行的 Daemon 退出并留下受截止时间约束的 shim，便于在同版本之间交接。使用 systemd 模板时采用服务停止或由监督进程接管崩溃恢复。
- 在同一路径启动相同版本，服务先取得独占锁，再核对账本、策略、实例证明、租约截止和 cgroup。中断的准入未提交就不会执行用户命令。已消费的命令键禁止自动重放。无法证明就绪的实例转入销毁流程。
- `retiring` 长时间未归零时检查宿主日志、槽位目录、cgroup 的 `cgroup.events` 和 `memory.events`。不得手改 SQLite 或按一个旧 PID 强行释放。无法证明销毁时保留预留。容量不足时先停止准入并排查。
- 升级前主动排空。版本、镜像、VMM 文件、限额或策略变化会影响接管资格。停止服务，确认 `inspect` 为零实例，备份完整私有状态并验证可恢复性，再使用新版本。禁止多 Daemon 共用状态、复制正在运行的状态目录或从旧账本接管新租约。

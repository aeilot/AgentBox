# 单机部署与操作

1.1 提供 x86_64 和 AArch64 静态宿主包、带 `agentbox` 命令行的 Python wheel、Node.js 包与独立校验和。首选[发布包安装指南](../../deploy/INSTALL.md)。下文还保留手工源码构建方式。安装包将宿主程序、脚本和已验证的本地 Guest 指向同一版本目录。`/usr/local/lib/agentbox/current/guest.env` 中的镜像摘要优先于 `host.env`。不要把两套安装路径交叉覆盖。

宿主通过 `--artifact-budget-mib` 控制全体 Group 的对象正文总量，默认 1024 MiB。`pool-status` 中的 `artifact_bytes` 和 `artifact_budget_bytes` 分别给出当前用量与上限。写入、覆盖、单键删除和整组删除与总量变更在同一事务。降额后仍可等长或缩小覆盖。磁盘水位独立控制写入。对象预算不覆盖审计历史、请求回执、WAL 和快照文件。

工作区与命名卷的宿主预算由 `--workspace-budget-mib` 和 `--volume-budget-mib` 分别设置，默认各 1024 MiB。工作区发布时要同时容纳旧版本和暂存预留。命名卷只在同组内复用相同数据块，提交前需要容纳新旧版本的全部不同块。

## 前提

- Linux x86_64 或 AArch64，原生 KVM，统一 cgroup v2，`cpu`、`memory` 和 `pids` 控制器，`memory.swap.max`、`memory.oom.group`、`cgroup.kill` 可用。私有执行要求 Landlock ABI 3+，全局池要求 ABI 6+，以 `doctor` 实际探测为准。推荐使用专用机器和当前受支持的内核。
- QEMU 系统模拟器和内置 seccomp，快照策略另需 `qemu-img`。验证过的 Linux 组合见[发布记录](../qualification.md)。选择支持 `snapshot-save`、`snapshot-load` 和相应 QMP 作业接口的版本才能使用实验池。
- Rust 1.90+、C 编译器、Python 3.11+、curl。系统服务模板依赖 systemd 254+ 的 [DelegateSubgroup](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html#DelegateSubgroup=)。也可直接提供已有委托的空子树。
- 默认最多 3 台，每台 768 MiB 的宿主限额包含 512 MiB Guest RAM 和相关开销。默认全机预算为 3 vCPU 和 2304 MiB。额外预留操作系统、控制面、共享内存页和磁盘空间。该配置不为物理内存提供独占保留。请在目标机器上测量上界。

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
| `/usr/local/lib/agentbox/current/agentboxd` | 管理员所有，普通用户只读、可执行 |
| `/usr/local/lib/agentbox/current/deploy/delegated.py` | 管理员所有，普通用户可读 |
| `/usr/local/lib/agentbox/current/image/{kernel,initrd.gz}` | 独立可信构建的只读文件，服务账户可读 |
| `/etc/agentbox/host.env` | 管理员维护，写入 `AGENTBOX_IMAGE_DIGEST=sha256:…`。默认不设置 `AGENTBOX_POOL_FLAG` |
| `/etc/systemd/system/agentbox.service` | 复制模板后用 `systemd-analyze verify` 校验 |
| `/var/lib/agentbox` | 服务账户独占，0700，含账本、认证摘要、实例目录 |
| `/run/agentbox/api.sock` | 0660，客户端需有 `agentbox-clients` 组权限和有效令牌 |

下文操作命令中的 `agentboxd` 对应 `/usr/local/lib/agentbox/current/agentboxd`。服务单元从系统目录查找 QEMU。

为 `agentbox` 创建无登录服务用户，主组为 `agentbox-clients`，补充组为 `kvm`。客户账户只加入 `agentbox-clients`。不要让租户以服务 UID 登录。安装后运行 `systemctl daemon-reload` 和 `systemctl start agentbox`。模板的 Python 监督进程位于 `control`，为 `slots` 开启三个控制器。每个 `abx-<id>` 叶节点仅承载该 VM 的 shim 及其后代。

`agentboxd` 异常退出时，监督进程在同一服务内重启它，保留独立 shim。在一分钟内最多重试三次，之后由 systemd 按单元策略处理。**整个单元停止、监督进程死亡或机器重启都可能终止工作负载。** 单独的控制面崩溃恢复不能替代应用检查点。

同版本、配置不变时，可以用 `systemctl reload agentbox.service` 做计划内的控制面交接。监督进程仅替换 Daemon。已建立的命令流由 shim 保持，新请求在交接窗口可能短暂不可用。[重载命令](../../deploy/delegated.py)通过 pidfd 通知监督进程，在新 Daemon 完成启动对账、建立监听、核实进程身份后才成功返回。40 秒内无法确认会报错，先检查单元日志和账本，避免盲目重放命令。重载不会更新监督进程的环境变量，变更模板、镜像或二进制文件请走排空升级流程。

### 规格、预算和资源压力

初装的主规格为 1 vCPU、512 MiB Guest RAM，宿主为每台预留 768 MiB。通过 `/etc/agentbox/host.env` 添加额外规格时，先将[规格目录](../1.1.md#approve-additional-machine-profiles)和构建产物放在管理员控制、服务账户可读的固定路径。用同样的配置运行 `doctor`，排空并停服后再改配置。

```sh
AGENTBOX_MAX_SLOTS=6
AGENTBOX_HOST_MEMORY_MIB=8192
AGENTBOX_HOST_OPTIONS="--host-vcpus 8 --min-available-memory-mib 1024 --profiles-file /etc/agentbox/profiles.json"
```

主机还要给控制面、内核和其他进程预留足够资源。三个上限同时约束新建、在用、停放、重置和等待销毁的实例。不要按 Agent 数量规划物理容量。

可用内存低于水位时，新申请会收到 `MemoryPressure`。运行时先缩减就绪库存，再选择最早停放的会话。若内存读数不可用，只阻止新增分配，保留停放会话。恢复后允许继续补货。`--min-available-memory-mib 0` 关闭这项检查。

### 凭据

用服务身份执行 `agentboxd provision --state-dir /var/lib/agentbox --principal team-a --out /var/lib/agentbox/team-a.key`，随后由管理员把该文件安全交给目标用户，权限 0600。原始凭据只输出到新文件，验证表仅保存摘要、主体和池权限。相同主体的凭据能访问该主体全部项目。不同授权范围应采用不同主体。

`agentboxd revoke --state-dir /var/lib/agentbox --token-file /secure/path/team-a.key` 读取原始凭据以移除对应授权记录。若原始令牌已丢失，应检查受保护的 `credentials` 目录与发证记录，停服核对失效范围。在 Linux 强制模式下，独立守卫检查发租凭据的文件描述符、所有者、权限、链接数和原路径身份。撤销该凭据会终止它发放的租约，守护进程离线时也生效。只撤销打开某条命令流的第二张凭据不能撤销第一张凭据发放的租约。开发模式没有独立守卫。无法确认凭据归属时，暂停全局池或停止整个服务，保持状态目录完整。

### 配置全局库存

以下设置写入 `/etc/agentbox/host.env`，与镜像摘要分行保存。环境文件应由管理员独占写入。每次只选择一种池策略，改变环境后排空并重启服务。禁用时移除该行。

```sh
AGENTBOX_POOL_FLAG="--warm-target 3 --min-free-mib 1024"
```

这会启用单次租用池。为允许的主体通过 `provision --global` 各自签发令牌，应用使用 `reuse="fresh"`。只有在受控信任域需要验证同一台 VM 跨组使用时，才使用下列替代配置及 `reuse="global"`。另为审批通过的主体使用 `provision --global --allow-snapshot-reuse` 签发专用凭据。仅带 `--global` 的凭据及历史凭据不能申请快照池，也不能在同主体的快照租约上发起执行。

```sh
AGENTBOX_POOL_FLAG="--warm-target 3 --allow-snapshot-reuse --max-snapshot-resets 1000 --min-free-mib 2048"
```

固定目标要为应用批次留足库存。默认服务上限为三台，若已全部出租，补货须等待容量。默认 `--idle-s 300` 限制就绪实例空闲时间。快照模式预留原始文件和并发工作副本所需的磁盘与页缓存，实测后调整宿主余量。`--min-free-mib` 默认 128，上述数值仅为配置示例。水位低时停止新工作和补货，已提交回执仍可查询，停止和删除仍可请求。水位检查无法保证将来的写入一定成功。

### 监控、暂停与恢复

以服务身份执行。以下示例将操作员命令绑定到同一状态目录。

```sh
state=/var/lib/agentbox
agentboxd pool-status --state-dir "$state"
agentboxd inspect --state-dir "$state"
```

`pool-status` 通过当前库存、最近 1,000 条宿主事件与异常索引，报告配置、写锁、状态分布、过渡耗时、最高代次、占额、可用磁盘、可用 inode 和近期隔离事件。`writer_locked` 只说明有持锁者，须结合 `client.info()`、工作负载探针和系统服务状态判断健康。`inspect` 对全库执行一致性检查，包括私有实例。

- `storage_pressure=true`、`unknown_intervals>0`、`quarantines_last_1000_events>0` 或过渡长期不结束时检查日志与审计。先查根因，再决定是否恢复。磁盘压力时优先扩容或清理无关文件，保留数据库、WAL、实例目录和凭据。现有实例在退役结算前仍然占额。
- `agentboxd pool-drain --state-dir "$state"` 用于计划维护。它拒绝新申请、停止补货并清退空闲库存。现有全局租约可以继续执行直到主动归还或原截止时间。私有执行不受影响。在 `pool-status` 中检查 `draining=true` 并等到 `reserved_mib=0`。若要升级整个服务，另需阻止私有任务提交并确认 `inspect.slots=0`。
- `agentboxd pool-pause --state-dir "$state"` 是紧急停止，会终止所有全局租约，拒绝新申请并阻止补货。标志持久化在私有目录。守卫约每 100 ms 检查一次，不提供硬实时响应承诺。离线时重新启动同版本服务完成账本核对和闲置实例清理。私有任务继续执行。
- 在排空或暂停状态下，确认全局 `reserved_mib=0`、维护结束或故障已解决后，执行 `agentboxd pool-resume --state-dir "$state"`。命令在写事务内检查遗留实例，存在任何全局占额时拒绝。先持久化新的准入序号，再清除两个标志。若持久化失败，修复后可重试。恢复不会复活旧租约和之前排队的申请。再次检查 `paused=false`、`draining=false`、库存、权限和有效任务。
- 排空与紧急暂停均能在 Daemon 离线时生效，处理剩余空闲库存仍需在线对账。两者同时为真时紧急暂停优先，执行排空不会撤销暂停。启用池之前先准备 `pool.lock` 和两个私有空文件 `pool.draining.reserve`、`pool.paused.reserve`。关闭时在同一目录中[改名](https://man7.org/linux/man-pages/man2/rename.2.html)，避免为每个标志再分配文件 inode。恢复时先补齐两个空文件并同步目录。文件系统仍可能因元数据空间不足、只读或 I/O 错误拒绝改名或同步。命令失败时不能假设已关闭，需要管理员通过宿主服务控制手段停止执行。

数据块和文件数量分别按状态目录与槽位卷的较低可用值计算。低于 `--min-free-mib` 或 `16 + 12 × 宿主槽位容量` 个可用 inode 时停止补货和新工作，保留读取、撤权和回收。后者为一次全量补货的目录、锁、套接字、日志、PID、快照文件和控制文件留出余量。两项都是准入检查，不保证其他进程不会抢用磁盘。

[statvfs](https://man7.org/linux/man-pages/man3/statvfs.3.html) 未报告 inode 总量的卷不参与 inode 最小值计算。两个卷都未报告时，`storage_available_inodes` 为 `null`，`agentbox_host_storage_available_inodes` 为 `NaN`，仍检查数据块水位。`agentbox_host_storage_watermark_inodes` 取最近一次启动配置，旧版只检查数据块时为 0。

### 重置失败时的操作

`pool-status` 报告 `draining=true` 且 `reset_blocked=true` 时，控制面已在隔离该实例的事务中停止新的全局申请。此时即使没有运维标志文件也不能发租，不能通过重启解除。控制命令的标准输出仅显示两个运维文件状态，请使用 `pool-status` 查询实际排空原因。

1. 保留状态目录及账本访问限制。根据 `reset_fault_seq` 获取 `pool_reset_fault`，按其中的 `quarantine_seq` 查找失败阶段、代次和 OOM 计数。`audit --after N` 不包含 N 本身。前一次恢复之后可能有多个实例失败，逐一核对。
2. 已在运行的任务有权继续运行。如果故障涉及镜像、工具或租户边界，立即执行 `pool-pause`，再核对租约与 CPU。正常停池和故障停池都不会自动重放未确认的执行。
3. 排查宿主、存储压力、VMM、镜像和控制通道，在专用测试实例上复验。确认 `pool-status.reserved_mib=0` 并用 `inspect` 核实账本。无法解释的重复异常应维持停池，或排空服务切回默认私有执行。
4. 确认可以恢复后，执行 `pool-resume`。成功时 `pool_resume_fence` 记录对应的 `reset_fault_seq`。核对新的状态、实际库存和新实例身份。恢复之后先做一次小流量交接，原有请求不能用来领取新租约。

### Prometheus 指标

以服务身份执行 `agentboxd pool-status --state-dir /var/lib/agentbox --prometheus` 可取得一份[文本格式](https://prometheus.io/docs/instrumenting/exposition_formats/)的宿主样本。命令只读本地状态并写入标准输出，不启动监听服务。将成功退出后的完整输出交给现有监控采集器。若使用文件采集器，请在同一目录写入临时文件并原子替换，限制采集目录的写权限。不得向采集账户转交状态目录、凭据、原始审计或服务 UID。

| 观测项 | 建议动作 |
| --- | --- |
| `agentbox_host_sample_timestamp_seconds` 长时间未更新或样本消失 | 检查采集进程和服务目录可用性。采样时间不能证明 Daemon 在线 |
| `agentbox_host_writer_locked == 0` | 对照计划维护、服务状态与 SDK 探针，区分离线窗口和异常停机 |
| `agentbox_host_last_quarantine_sequence` 或 `agentbox_host_last_unknown_cpu_sequence` 增长 | 以新序号为起点取证，`audit --after` 使用该序号减一。停止新的相关租约，复查隔离与结算。历史事件不会在第 1,001 条新事件到达时丢失 |
| `agentbox_pool_reset_blocked == 1` | 全局池因重置异常自动排空。核对 `reset_fault_seq` 和失败阶段，评估是否需要紧急暂停，禁止自动恢复 |
| `agentbox_pool_oldest_transition_seconds` 持续超过 75 | 检查启动、撤权、重置或退役阻塞。超过此值仍可能有待核实的内核资源，不要提前退额 |
| `agentbox_host_storage_pressure == 1` | 检查可用字节、可用 inode、两项水位和 `agentbox_host_ledger_bytes` 的斜率。确保紧急标志和最终回执仍有空间 |
| `agentbox_pool_draining` 或 `agentbox_pool_paused` 为 1 | 排查当前运维动作，观察 `agentbox_pool_slots` 各状态及 `agentbox_pool_reserved_bytes` 是否按预期收敛 |

状态和承担方标签使用固定枚举。全局槽位按 7 种状态分列，预留按 `groups` 与 `pool` 分列，均排除私有实例。`agentbox_host_pending_admissions` 包含所有已写入且未结束的准入，包括私有请求。账本大小是主文件、WAL 和共享内存的逻辑长度总和。驻留内存和文件系统实际占用仍需宿主指标。所有样本使用 [Prometheus 基础单位](https://prometheus.io/docs/practices/naming/)。指标和状态不含主体名、租约标识、命令或令牌。

### 全机指标与全局池指标

`pool-status` 的 `states`、`reserved_mib` 和 `reserved_vcpus` 仍只描述全局池。使用同一快照的 `host_reservations` 同时查看私有和全局预留。对比[混合规格验收](../../tests/profiles.py)中 1 vCPU 的单次预热实例和 2 vCPU 的私有实例，池指标是 1 vCPU，全机指标是 3 vCPU。

| Prometheus 指标前缀 `agentbox_host_` | 观察口径 |
| --- | --- |
| `reserved_slots`、`reserved_vcpus`、`reserved_bytes` | 所有尚未释放的物理预留，与 `capacity_slots`、`capacity_vcpus`、`capacity_bytes` 对照。全机数已含池中实例 |
| `parked_sessions`、`shared_members` | 逻辑对象数。两位共享成员可只占一台 VM，停放的原 VM 继续占额 |
| `memory_available_bytes`、`memory_watermark_bytes` | 宿主可用内存估算与准入水位。关闭检查或读数不可用时，可用量显示 `NaN` |
| `workspace_bytes`、`workspace_staged_bytes` | 两项相加对照 `workspace_budget_bytes`。暂存预留已包含 `workspace_uploaded_bytes` |
| `volumes`、`volume_logical_bytes`、`volume_stored_bytes` | 卷数量、逻辑大小和按组去重后的字节。仅最后一项计入 `volume_budget_bytes` |

### 告警规则样例

[规则文件](../../deploy/agentbox.rules.yml)只定义检测条件，不会修改池状态。它假设监控任务名为 `agentbox`，每个实例标签只对应一台主机，每 30 秒更新一次采样并评估规则。按实际采集配置替换 `job` 选择器、时钟偏差及等待窗口。用[规则测试](../../deploy/agentbox.rules.test.yml)验证触发和解除条件，详见 Prometheus 的[规则配置](https://prometheus.io/docs/prometheus/latest/configuration/alerting_rules/)和[规则单元测试](https://prometheus.io/docs/prometheus/latest/configuration/unit_testing_rules/)。

```sh
promtool check rules deploy/agentbox.rules.yml
promtool test rules deploy/agentbox.rules.test.yml
agentboxd pool-status --state-dir "$state" --prometheus > agentbox.prom
promtool check metrics < agentbox.prom
```

`AgentBoxResetBlocked` 持续到管理员恢复。`AgentBoxQuarantineChanged` 和 `AgentBoxCpuGapChanged` 关注十分钟内的序号变化，包含回退。只有新接入时的一条历史样本无法触发变化检测。接入前先核对历史序号。`AgentBoxMetricsUnavailable` 可区分同一任务下缺少样本的主机，覆盖抓取失败、采集器正常但文件缺失、采样时间偏差超过两分钟等情况。主机从服务发现清单完全消失时，还需与外部主机清单核对。维护期间按实际排期处理写锁告警。

## 审计与恢复

- `inspect` 以只读事务检查 SQLite、外键、活跃租约、配额与创建销毁平衡。`reserved_mib = groups_mib + pool_mib`。`settled_cpu_us` 只包含已结算区间，`unknown_intervals` 表示计量不完整。这个命令不探测存活性，实例真实状态由在线控制面核对。
- `audit --after N` 输出私有 JSON Lines，`seq` 严格递增。运行时先固定尾序号，再分批读取，每批至多 128 行，输出阻塞时不持有整段 WAL 读事务。按序列号向外归档，保留原始访问控制。日志中包含主体、请求 ID、物理实例和租约关联。不得转交租户。当前没有自动轮转，监控状态盘、WAL、快照与 inode 空间。
- `SIGTERM` 或 `SIGINT` 停止接收请求并尝试销毁所有 VM。`SIGUSR1` 仅让独立运行的 Daemon 退出并留下受截止时间约束的 shim，便于在同版本之间交接。使用 systemd 模板时采用服务停止或由监督进程接管崩溃恢复。
- 在同一路径启动相同版本，服务先取得独占锁，再核对账本、策略、实例证明、租约截止和 cgroup。中断的准入未提交就不会执行用户命令。已消费的命令键禁止自动重放。无法证明就绪的实例转入销毁流程。
- `retiring` 长时间未归零时检查宿主日志、槽位目录、cgroup 的 `cgroup.events` 和 `memory.events`。不得手改 SQLite 或按一个旧 PID 强行释放。无法证明销毁时保留预留。容量不足时先停止准入并排查。
- 升级前主动排空。版本、镜像、VMM 文件、限额或策略变化会影响接管资格。停止服务，确认 `inspect` 为零实例，备份完整私有状态并验证可恢复性，再使用新版本。禁止多 Daemon 共用状态、复制正在运行的状态目录或从旧账本接管新租约。

### 对照历史事件复算

在隔离的恢复副本或停服后的私有状态目录中，用服务账户运行[独立复核工具](../../tools/check_ledger.py)。它以 SQLite 只读模式访问一份完整的 0.2、1.0 或 1.1 账本，保持一个一致的读取视图。命令不访问 Guest、执行客户代码或写入账本记录。

```sh
agentboxd inspect --state-dir "$state"
python3 tools/check_ledger.py "$state/ledger.sqlite" --require-empty
```

`--require-empty` 要求所有预留释放。省略时也能检查现有库存和未结束的区间起点。运行中的读事务可能阻碍 WAL 回收，应在离线副本上做长时间复核。SQLite 备份请使用支持 WAL 的方式。仅复制运行中的 `ledger.sqlite` 可能漏掉已提交内容。

工具从第一条 `audit` 记录开始，按顺序验证物理实例、前后代次、基线证明、发租和撤权、每段 CPU 起止值和预算。最后与 `groups` 的已计量 CPU、完整性标志及 `slots` 的现状比对。跨组交接在后一组真正获得租约时才计入。`measured_group_cpu_us` 与 `measured_pool_cpu_us` 都是已测小计。尚未结算的执行不在小计中。

| 退出码 | 含义 |
| --- | --- |
| 0 | 已检查的历史与现状一致，已结算区间没有计量缺口 |
| 1 | 文件、版本、事件顺序、核算或清场要求未通过，需检查原始记录和目标版本 |
| 2 | 历史与现状一致，存在未知 CPU 区间。保存缺口和原因，不得视为完整账单 |

检查输出不包含租户标识及原始事件。读取时间随事件数增长，内存随历史物理实例和组的数量增长。早期版本缺少重放字段时不推断迁移前的历史。结果仅反映同一份可信账本内部的一致性。它无法独立证明底层硬件计数正确、原始记录未被整体替换或设备已完全复位。

### 宿主重启后的处置

Linux 宿主开机标识发生变化、且上次仍有任意全局预留时，服务会在开放 API 前持久化暂停。私有执行按正常准入规则处理。仅重启 Daemon 时走同一次开机内的接管检查。

1. 对比两次 `start` 的 `boot` 和每条 `host_restart`。服务不会联络上一内核的控制套接字或向旧 PID 发信号。新内核已经存在同名叶节点、状态锁被占用、委托根变化或开机标识无法核实时，启动失败，原预留仍保留。先检查状态目录是否误用、是否另有服务和残留进程。
2. 确认 `inspect` 清场、旧租约失效且 `pool-status` 显示暂停。已提交到 SQLite 的 `final_cpu` 可继续结算。缺少终值时检查 `last_unknown_cpu_seq` 以及 `unknown_intervals`。保留缺口记录，不能拿组的 `measured_cpu_us` 替代缺失的总用量。
3. 确认组数据、已提交的请求和应用外部副作用。需要追溯的操作单独核对，禁止自动重放。核对通过后执行 `pool-resume`，验证新实例和独立身份。

### 独立恢复演练

[离线恢复测试](../../tests/recovery.py) 使用两个一次性的私有状态目录。先排空并停服，核对写锁已释放、账本无实例、物理目录为空。用 SQLite 备份接口复制测试账本，验证完整性和外键。在另一个服务目录重新发放测试凭据并设置排空标志，再开放原主体读取 Group 数据。确认旧凭据和其他主体不能读取、旧租约不能执行、已消费的请求不会触发重复运行。解除排空后申请新实例并重新核对清场结果。真实恢复需要另外核对备份时间点之后发生的业务操作与撤销记录。

[控制面中断测试](../../tests/interruptions.py) 在另一组保持双向流时分别中断首次预热、撤权和重置。即便 shim 最终报告新一代就绪，未提交的实例也必须销毁。

[虚拟宿主断电测试](../../tests/reboot.py) 只在可销毁的 Linux KVM 实验机中运行。为每种策略单独准备一个 768 MiB 的 ext4 测试卷，挂载在 `/run/abx-reboot`。创建空目录 `/run/abx-reboot/test`，由专用非 root 服务账户独占。工作负载 Guest 不挂载该卷。两次启动须使用同一个卷、同一程序、同一账户、同一委托路径与配置。不要复制真实系统状态。

以服务账户在已委托的控制组中执行下列命令，将示例中的 `snapshot` 分别替换为待测策略 `snapshot` 或 `replace`。

```sh
python3 deploy/delegated.py run python3 -u tests/reboot.py --phase prepare \
  --strategy snapshot --daemon "$PWD/target/release/agentboxd"
```

外部实验环境收到 `ABX_REHEARSAL_LIVE` 后强制停止该虚拟机并以同一测试卷重新启动，保持原运行时版本。在新内核中重新建立同一委托，执行第二阶段。脚本自身不会关闭任何主机。

```sh
python3 deploy/delegated.py run python3 -u tests/reboot.py --phase recover \
  --strategy snapshot --daemon "$PWD/target/release/agentboxd"
```

[存储压力测试](../../tests/storage.py) 仅用于可销毁的 Linux 测试机。测试进程需要独立的 [systemd 临时文件系统](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#TemporaryFileSystem=)，拒绝普通磁盘、错误的挂载点、非空目录和其他容量。不要将生产目录或状态库传给它。复现方式如下。

```sh
sudo systemd-run --quiet --wait --collect --pipe --uid="$(id -u)" \
  --property=SupplementaryGroups=kvm \
  --property=Delegate=yes --property=DelegateSubgroup=control \
  --property=TemporaryFileSystem=/run/abx-pressure:rw,nosuid,nodev,size=64M,nr_inodes=256,mode=1777 \
  --working-directory="$PWD" /usr/bin/python3 deploy/delegated.py run \
  /usr/bin/python3 -u tests/storage.py --daemon "$PWD/target/release/agentboxd"
```

[临时文件系统](https://docs.kernel.org/filesystems/tmpfs.html)必须为空、独立挂载，容量 64 MiB，限 256 个 inode。测试分别耗用 inode 和数据块至低水位以下，核对拒绝新工作、保留读操作和回收。停掉测试控制面后，确认分配数据块和新建空文件都返回 `ENOSPC`，再排空并检查原租约双向读写，紧急暂停并检查旧流结束。释放测试文件后重启，核对持久对象、旧租约和 CPU，再恢复发租。实际磁盘、只读文件系统、I/O 故障和断电需另外验收。

### 从 0.2 或 1.0 升到 1.1

停止新增申请，排空全局池和私有租约，处理尚未保存的工作区及停放会话。`inspect` 报告零实例后停服并使用旧版工具备份。重新构建 Guest。宿主、Guest 协议 7、镜像摘要、特殊工具镜像与服务模板需一起更新。

首次启动将账本从版本 2 或 3 迁移至 7。检查 `inspect`、`pool-status`、`info`、历史对象与用量。用新 Group 完成一次私有租约及保存、读回、回收，再逐步恢复全局库存。测试范围见[升级与回退](../../tests/upgrade.py)。

回退时使用原程序和原 Guest，在单独目录恢复升级前备份。旧程序拒绝版本 7。升级后的新写入、凭据撤销、外部副作用和已消费请求键必须另行对账。不要手工降级版本号。见[安装与恢复](../../deploy/INSTALL.md#upgrades-and-recovery)。

### 从 0.2 升到 1.0 的历史步骤

停止新的客户端提交，使用 `pool-drain` 排空并检查私有和全局实例全部归零。停服后，用[离线备份工具](../../tools/backup_ledger.py)在独立私有目录生成副本并单独保存摘要。先在新目录演练恢复。只有应用数据、历史回执和资源计量随账本保留。凭据需重新签发，恢复目录中的全局池默认暂停。具体命令见[升级和回退](../../deploy/INSTALL.md#upgrades-and-recovery)。

1.0 首次打开版本 2 账本时，在同一写事务中建立宿主对象计量、导入现有对象总量并将 `user_version` 升至 3。启动和 `inspect` 独立核查现存对象字节数。如需退回 0.2，切换到升级前备份，保留新账本以核对后续写入。0.2 拒绝打开版本 3。禁止手工更改版本号。

### 0.1 到 0.2 的历史升级步骤

1. 禁止新提交，排空并停止原服务。用原版 `inspect` 核对没有活跃实例。离线备份完整私有状态和原程序、单元、镜像及配置。先在隔离副本上演练还原。
2. 0.2 首次启动以同一事务将 SQLite `user_version` 从 1 升至 2。旧快照库存标为 `pooled`。新指纹、Guest 内部协议 v4 及封存格式要求重建旧 VM。升级早期的 0.2 测试版也要重新运行 `tools/build_guest.py`，同步替换镜像摘要，并在排空后切换 Daemon。公共 SDK 协议仍为 v1。不要对同一个账本交错使用新旧 Daemon。
3. 先关闭池验证私有执行，检查资料读取和资源核算。再开 `replace`，只授权试点主体。出现异常立即停止新提交并按上面的暂停步骤处置。
4. 需要回退时先排空、停服并单独保存新状态，再还原升级前的完整离线副本和旧程序。旧副本不含升级后的写入和已消费请求 ID。先对账业务副作用和撤销记录，轮换可能重新有效的凭据。禁止直接降级打开新版账本或自动重放未知命令。

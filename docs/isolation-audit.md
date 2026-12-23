# AgentBox 隔离边界与验证记录

## TL;DR

1.1 的短测验证了已实现的授权、隔离选择、换租与计量行为。历史审计只覆盖记录中的版本。没有独立评审或长时生产验证结论。

## 1.1 新增的信任边界

| 入口 | 约束 | 验证与局限 |
| --- | --- | --- |
| 同组共享 | 显式选择，同组同凭据，成员共享 UID、临时目录和硬截止。独立命令流不提供成员间访问隔离 | [成员退出和崩溃恢复](../tests/shared.py)。彼此不信任时使用独占策略 |
| runc、gVisor 与工具镜像 | 只在批准的私有离线 VM 中运行。模式与镜像不匹配时拒绝，外层 KVM 要求不变 | [容器命令与文件](../tests/isolation.py)、[桌面与浏览器](../tests/visual.py)。需单独审核镜像和所用运行时 |
| 项目版本与卷 | 未提交的临时目录不属于干净库存。项目按版本交接，卷数据块的共享范围限单个 Group | [项目](../tests/workspaces.py)、[卷](../tests/volumes.py)、[归档](../tests/archives.py)。逻辑删除不保证介质擦除 |
| 私有停放与重连 | 停放期间继续计费。轮换旧句柄与输入权限。跨组池不能接收保留会话 | [会话](../tests/sessions.py)和[任务](../tests/jobs.py)检查旧句柄、到期与重连。保留状态不保证宿主故障后可恢复 |
| 具名网络和远程网关 | 区分宿主拉取、Guest 显式通道及受限命令入口。默认无网卡。网关绑定单独证书和 Group 范围 | [端口](../tests/network.py)和[网关](../tests/remote.py)验证功能。映射服务必须能独立处理不可信输入 |
| 跨 Group 全局池 | 默认关闭。`fresh` 要求未出租的 VM。`snapshot` 需要显式同意，限同一信任域 | [换租](../tests/pipeline.py)、[中断](../tests/interruptions.py)、[压力](../tests/storage.py)。标记消失不能证明所有内存、设备或时间侧信号都已清除 |

[1.1 版本验证](qualification.md)列出真实运行范围。新增镜像、库和工具需要按部署版本独立评估。下面的依赖清单、审计结论和长测故障保留原日期与基线。

## 0.2 审计基线

审计日期为 2026-12-23，范围是单机 Linux KVM、固定镜像、独占 MicroVM、无外联与无宿主挂载的执行路径。比较基线为 [85160cc](https://github.com/aeilot/AgentBox/tree/85160cc5d278e76f0131ee1afa7a1b3958848636)。本次为项目内部的设计检查、源码检查、公开依赖公告核对和隔离回归，未取得独立第三方认证。

## 1.0 交付范围

本记录保留 0.2 审计的实际版本、故障和处理过程。1.0 新增宿主对象总预算和部署工具。新增回归涵盖重复请求不误删新对象、旧账本带数据迁移、停止服务后备份、恢复时不导入凭据、两种策略在虚拟宿主骤停后的核算，以及安装路径和镜像校验。详见[1.0 验收记录](qualification-1.0.md)。原机快照只限相同信任域试用。没有完成长时稳定性验收或独立安全评审。

## 适用结论

| 使用方式 | 当前建议 |
| --- | --- |
| 同一组织、受控调用方、无真实密钥的试点 | 先验证默认私有执行。可在专用主机上小流量试用 `--warm-target 3` 和 `reuse="fresh"`，按下文逐项验收 |
| 同一信任域且需要原机跨组交接 | 使用独立试验主机显式开启快照。保留紧急停池权和回收审计 |
| 相互不信任的外部租户，或持有生产密钥的任意 Guest 代码 | 暂不开放。优先隔离宿主和身份域，完成独立评审、目标机验收和恢复演练 |

实例验收证明的是指定检查通过。文件标记消失、新随机样本或多小时无故障，都不能证明所有内存、内核内部状态、设备缓存和侧信道完全隔离。

## 信任关系和检查方法

把 SDK 参数、Guest 程序、输出、租后文件和旧租约都视为不可信。服务 UID、状态目录、镜像交付、Linux/KVM、QEMU 及依赖、shim、守卫、Daemon 和首次启动的 PID 1 属于可信计算基。项目没有为每个 VM 分配独立宿主 UID。租户不应拥有该 UID、Guest 控制通道、宿主 cgroup 或运维命令权限。

1. 从客户端认证和整批准入沿调用链检查到命令流、撤销、换代、销毁和故障恢复。核对每次写事务前后的实例身份、执行权限、额度承担方及截止时间。
2. 使用隔离测试目录中的真实 QEMU/KVM、不同主体和原始 AI Pipeline 的五个处理函数。按两种策略分别核对 VM 生命周期、Guest 可见状态和结算记录。
3. 在专用测试服务中观察进程中断、策略暂停、授权删除、回收失败、磁盘压力、旧请求重放和部分提交的失败结果。所有失败路径都要求保留未确认的占额。
4. 按[长稳验收方法](endurance.md)持续核对每条 CPU 区间、物理实例归属、身份、标记、资源变化和最终 SQLite 一致性。

## 发现与修复

下表按潜在后果分级。高风险项直接影响跨主体交接或授权，运维项影响可用性和计量质量。复查路径列出相应的实现及测试。

| 风险与原有缺口 | 落地处置 | 复查路径 |
| --- | --- | --- |
| 高 · 从恢复后的工作文件重新计算封存摘要，跨代信任会随可变元数据改变 | 只封存首次验证前的原始快照。基线独立于 VMM 可写目录，逐次新建、校验、挂接并删除工作副本。新代次必须沿用原始摘要 | [VMM](../src/bin/agentboxd/vm.rs)、[事务](../src/bin/agentboxd/store.rs)、[故障](../tests/faults.py)、[双组交接](../tests/pipeline.py) |
| 高 · 宿主与 Guest 的旧消息可能无法区分具体代次和命令 | Guest v4 先探测再单次验证，帧双向绑定挑战和执行 ID。检查缓冲区、控制通道和随机样本，拒绝旧上下文 | [Guest](../guest/guest.py)、[shim](../src/bin/agentboxd/shim.rs)、[协议测试](../tests/test_guest.py) |
| 高 · 已建立的执行流可能一直存活到原租约截止 | Linux 守卫固定发租凭据的文件身份，检查授权路径和暂停标志。通过预打开的 `cgroup.kill` 实施撤权。控制面重启不恢复旧租约 | [守卫](../src/bin/agentboxd/guard.rs)、[策略](../tests/policies.py)、[系统服务](../tests/installed_pool.py) |
| 高 · 同主体的低权限凭据能否继承全局执行权 | 发租和执行各自核对全局权限。快照发证需要单独同意，旧授权在升级时保留单次租用范围。`fresh` 拒绝快照策略，未授权或暂停时拒绝新请求 | [请求校验](../src/bin/agentboxd/validate.rs)、[分派](../src/bin/agentboxd/api.rs)、[策略](../tests/policies.py) |
| 高 · VMM 与 shim 共享服务 UID，核验成员和写入范围不足 | 全局模式要求 Landlock ABI 6，shim 和 VMM 各自受限。QEMU 的目录写入限于独立子树。检查 cgroup 恰有对应的两个进程、无子层级且限制未变。每次开机复核镜像及工具摘要 | [Linux 约束](../src/bin/agentboxd/linux.rs)、[叶节点](../src/bin/agentboxd/limits.rs)、[内核观测](../tests/lifecycle.py) |
| 高 · 排队请求可能错过短暂的维护窗口 | 计划排空与紧急暂停使用持久化标志。恢复前检查全局库存为零，持久化新的准入序号。冻结测试服务完成开关后，再恢复调度并核实旧请求被拒绝 | [运维命令](../src/bin/agentboxd/config.rs)、[等待中的请求](../tests/faults.py)、[排空实测](../tests/policies.py) |
| 高 · 单台重置异常时同一池仍可发租，无法确定问题是否影响同一环境的其他 VM | 隔离未确认的重置时，在同一事务内写入全局排空记录。停止选择候选、最终提交和补货，重启后仍生效。人工恢复须先清场 | [运行时](../src/bin/agentboxd/runtime.rs)、[在租任务与等待者](../tests/policies.py)、[中断恢复](../tests/interruptions.py) |
| 运维 · 叶节点删除与 CPU 终值落盘之间存在中断窗口 | 先持久化终值，后移除空 cgroup，核实目录清理后才结算释放。未取得数据时记为未知 | [回收](../src/bin/agentboxd/host.rs)、[重开账本测试](../src/bin/agentboxd/tests.rs) |
| 运维 · 补货遇到私有排队、空间不足或服务停机 | 按各组首个可执行请求判断优先级，补货限并发和退避。低水位关闭新工作。退役期间再次检查仍在启动的 shim | [准入](../src/bin/agentboxd/admission.rs)、[水位与关机](../tests/policies.py)、[实际空间压力](../tests/storage.py)、[离线恢复](../tests/recovery.py) |
| 运维 · 同一私有请求在退役期间重复淘汰暖机，部分启动容量被其他组领取后大批次不再补足 | 只对仍缺少的容量决定淘汰数。允许按最新库存补齐可冷启的请求，分开控制私有和全局启动失败退避，只考虑每组首个请求 | [准入](../src/bin/agentboxd/admission.rs)、[混合争用](../tests/contention.py) |
| 运维 · 长时间导出会使读事务持有旧 WAL 视图 | 导出固定尾号，每 128 条释放读取事务，写 stdout 前关闭游标。库存检查只查当前实例、最新配置、最近 1,000 条事件与索引，记录最近隔离异常及计量缺口序号 | [导出](../src/bin/agentboxd/store.rs)、[监控](../src/bin/agentboxd/inspect.rs)、[指标](../src/bin/agentboxd/metrics.rs) |

### 回归中实际出现的失败

- 将验证改成每代仅一次后，原有封存点保留了第一次验证的身份。恢复后的重复验证被正确拒绝，策略测试没有拿到重置回执。封存移到首次挑战之前，重新构建两种架构的 Guest，原机交接通过。
- macOS HVF 测试曾在补货时关闭服务，两个启动中的 shim 晚于销毁请求建立套接字。旧测试实例在空闲截止后退出，已核对进程表。修复后新增启动中关机测试，并在 HVF 和 Linux KVM 复查。开发模式仅验证功能。
- 三台已就绪时只申请一个私有实例，原逻辑实际淘汰了两台。修复后核对了另外两台的原始实例 ID。六组争用三台容量时，两个不同的批次曾在有空位时仍等到 `PoolTimeout`。macOS HVF 和 Linux KVM 均复现了超时。修复后以并发批次验证实际分配的类型、租约及账单。
- Apple Virtualization.framework 外层测试机在一次故障回归和两次混合负载中以 `VZErrorDomain Code 1` 退出。三次均未取得完整结果，排除在通过数据之外。故障回归以相同输入重跑通过。混合负载的两次中断均发生在快照阶段完成后、单次租用阶段期间。需在独立宿主验证，尚不能从外层错误判断具体归因。
- `ae2c77e` 的 AArch64 首次恢复专项使用 2 vCPU、3 GiB 的第三台外层测试机。末次检查点为第 30 轮、45 次重置和 45 次交接，随后再次收到 `VZErrorDomain Code 1`。实验未正常结束，不计通过。不能从本次运行推断是并发宿主数量、负载强度还是其他因素导致外层停止。

## 长测中的失败与处置

[75fd239 的混合压力测试](https://github.com/aeilot/AgentBox/actions/runs/51225672532)两项均失败，未进入该次四小时验收。以下记录不计入通过样本。

- 单次租用模式处理完 100 轮、1,000 个租约，曾在启动时收到一次连接拒绝，发生隔离销毁。原实现在 `shim.sock` 出现时就连接，文件可能已由 [bind](https://man7.org/linux/man-pages/man2/bind.2.html) 创建，而 [listen](https://man7.org/linux/man-pages/man2/listen.2.html) 尚未完成。改为在私有目录中监听成功后再发布正式路径。首条状态请求仅发送一次。
- 快照模式完成 70 轮后出现一次重置结果不明，实例未获准重租。旧日志无法定位具体步骤。现在增加重置前的[双向排空确认](warm-pool.md)，读取内核套接字队列，检查恢复前后及验证暂停后的静默状态。旧代输入迟到是一种需要防范的情况，尚不能认定为本次根因。
- `quarantine` 记录保留固定词表中的失败阶段、可用的系统错误号和 cgroup 的 `oom_kill` 计数。进程突然消失或没有回执时保留空值，禁止重放未确认的操作。回归测试要求受损基线被定位为 `digest`，只能销毁。任何异常隔离销毁仍使混合验收失败。

[9581c0c 的快照复测](https://github.com/aeilot/AgentBox/actions/runs/51232554969/job/158249253483)在第 30 轮遇到一次首次重置超时。两台归还实例中一台恢复通过，另一台超过 15 秒后隔离销毁，`oom_kill` 为 0。该作业判失败。后续诊断将超时前最后一个等待步骤及其停留时间记入 `shim.stalled`，不改变总时限，也不记录任何输入输出。

[94019d7 的快照诊断](https://github.com/aeilot/AgentBox/actions/runs/51235043164/job/158257447826)完成 100 轮争用、1,000 份租约和 700 次重置，CPU 未知区间为零。该版本没有复现上一次超时，尚不能据此判定根因。后续版本把重置失败和重启后发现的未提交重置都纳入[自动排空](warm-pool.md)。

[a4d8fd0 的首次恢复专项](https://github.com/aeilot/AgentBox/actions/runs/51238843168/job/158270055926)先通过了 100 轮混合争用，随后在 30 分钟专项中失败。最后已完成的检查点为 54 轮、81 次重置和 81 次交接。此后有一台 VM 在 `verify` 阶段等待 13,957 ms，达到 15 秒总时限。快照已加载，VMM 状态为运行，验证请求已写入宿主通道，未取得完整回执。该次作业不计通过。

Guest v3 在发出就绪帧后即允许封存，恢复后只用一次验证请求兼做首次双向通信。观察点无法区分消息传输、Guest 调度及验证中的等待。[QEMU 8.2.2 的 virtio-serial 恢复流程](https://github.com/qemu/qemu/blob/v8.2.2/hw/char/virtio-serial-bus.c#L669-L744)包含延后执行的设备回调，[Linux 端口读取路径](https://github.com/torvalds/linux/blob/v6.18/drivers/char/virtio_console.c#L494-L507)会在检查时读取队列。现有证据不足以归因于某一个设备或内核事件。

Guest v4 在封存前确认双向收发并检查静默窗口。恢复后分开记录 `probe_write`、`probe`、`verify_write`、`verify`。等待首次验证期间定期重新检查设备队列，避免无限等待单个通知。错误的探测回执不能触发验证材料发送。没有延长重置时限、重发业务命令或放宽身份检查。后续验收区分首次恢复与连续换代，见[长稳计划](endurance.md)。

[87fff9d 的磁盘验收](https://github.com/aeilot/AgentBox/actions/runs/51233340472/job/158251863566)在 64 MiB、256 个 inode 的临时卷上分别验证两条准入水位。控制面离线且两种资源均已耗尽时，已发租的流在排空后仍可读写，紧急暂停后 93 ms 中断。恢复后旧句柄被拒，计量完整，新租约使用新实例。仅为该次观测。

## 强制隔离下的专项验收

[75fd239 的 Linux 作业](https://github.com/aeilot/AgentBox/actions/runs/51224286901/job/158221634715) 使用 x86_64 KVM、内核 `7.0.0-1020-azure`、QEMU 8.2.2、cgroup v2 和 Landlock 隔离域。以下延迟是该次运行从调用运维命令到客户端观察到流终止的时间，包含命令启动和调度延迟。它们不代表最坏情况或响应承诺。

| 场景 | 观测结果 |
| --- | --- |
| Daemon 离线，紧急暂停或撤销发租凭据 | 分别为 65 ms、97 ms。已有私有双向流继续收发 |
| 单独挂载的 64 MiB tmpfs 达到 `ENOSPC`，Daemon 离线 | 79 ms。恢复可写空间后确认旧租约已销毁，持久对象保留，无未知 CPU 区间。恢复发租后使用新 VM |
| 已安装 systemd 服务，服务与应用使用不同 UID | 计划排空保留两条流。升级为紧急暂停后，全局流被撤销，私有流继续。销毁确认后可以恢复库存 |
| 维护窗口覆盖整个排队请求的休眠期 | 恢复后的旧请求及其同键重试均被拒绝，没有分配新实例 |
| 排空、停服、恢复到新状态目录 | 仅复制离线账本，重新发证。已消费的请求不重复执行，旧凭据和其他主体不能读取，新凭据可恢复本组持久对象和计量记录 |
| 混合申请 | 六个 Group 同时申请十份租约，三台物理容量。两种模式都完成一次突发，核对每次绑定、类型、身份、CPU 结算及销毁记录 |

`75fd239` 的磁盘实验仍有可用的 inode 和目录创建能力。它没有模拟介质错误或宿主突然断电。跨机型、长时段的结果按[长稳验收](endurance.md)另行统计。

在 [94019d7 的 Linux KVM 控制面中断回归](https://github.com/aeilot/AgentBox/actions/runs/51235019225/job/158257363180)中，三个中断点分别为首次预热尚未提交、撤权尚未确认、原机重置尚未提交。每次保留另一组正在运行的双向流。未确认的实例保持原承担方占额，确认销毁后释放。即便独立 shim 已报告下一代就绪，失去对应提交的实例仍须销毁。四个物理实例的 CPU 区间及宿主和组的总量均已核对。

## 虚拟宿主突然停止

[两阶段恢复实验](../tests/reboot.py)运行在 2 vCPU、2 GiB 的临时 Linux AArch64 虚拟宿主内。实验使用 Linux 6.18.70-0-virt、QEMU 10.1.5、KVM 和 cgroup v2，状态卷是独立的 768 MiB ext4 虚拟磁盘。旧测试发现一处计量歧义。丢失末段计数器后 `complete=false`，但 `cpu_us` 仍给出此前小计 0。修复后缺失的总量为 `null`，已测小计由 `measured_cpu_us` 单列。

本次构建的 Daemon SHA-256 为 `2cb97e0758fe215540b412ba36131327302dec5d40e29b14ed0e95d0b55d28f8`，Guest 镜像为 `sha256:104fe4f8a4d55fb589ad4deda9b87800a60dce6a0dc6764a8eacb3d6b826916b`。两种策略各用独立新卷，在租户的双向流活跃、对象已提交且 WAL 非空时，外层测试程序通过 [VZVirtualMachine.stop](https://developer.apple.com/documentation/virtualization/vzvirtualmachine/stop%28completionhandler:%29) 停止临时宿主，随后用原卷启动另一台同配置宿主。

| 断电时的策略 | 新内核的首次对账 | 管理员恢复后 |
| --- | --- | --- |
| `replace` | 自动暂停，销毁回执 1，重置回执 0，未知 CPU 区间 1 | 旧请求没有重复执行。新组使用新实例，核算完整，清场后零预留 |
| `snapshot` | 自动暂停，销毁回执 1，重置回执 0，未知 CPU 区间 1 | 旧句柄失效。另一组取得不同实例，标记检查通过，清场后零预留 |

两个实验均验证开机标识变化、原组对象持久性和其他主体不能访问。虚拟磁盘使用禁用缓存与完整同步模式。实验模拟运行中的 Linux 宿主突然消失，未覆盖物理介质掉电、磁盘固件、写缓存损坏或文件系统自身故障。复现条件见[运维手册](operations/host.md)。

## 依赖与镜像

RustSec 复查时使用 `cargo-audit 0.23.0`，公告库固定为 [29d9e4e8](https://github.com/RustSec/advisory-db/tree/29d9e4e844651b31bd6068413007e75158cdb6e4)。原锁文件有 4 条漏洞公告匹配和 1 条不健全实现警告。更新后的 [Cargo.lock](../Cargo.lock) 共检查 97 项，匹配与警告均为零，没有忽略规则。公告命中表示相关版本在公告范围内，不等于已确认运行时触达所有相关代码。

| 依赖 | 调整 | 公告 |
| --- | --- | --- |
| rusqlite 和 libsqlite3-sys | 0.39.0 → 0.44.0，0.37.0 → 0.41.0，内置 SQLite 3.55.0 | [RUSTSEC-2026-0459](https://rustsec.org/advisories/RUSTSEC-2026-0459.html) |
| serde_json | 1.0.154 → 1.0.157 | [0649](https://rustsec.org/advisories/RUSTSEC-2026-0649.html)、[0650](https://rustsec.org/advisories/RUSTSEC-2026-0650.html)、[0659](https://rustsec.org/advisories/RUSTSEC-2026-0659.html) |
| rustix 测试依赖 | 1.1.4 → 1.1.6 | [RUSTSEC-2026-0486](https://rustsec.org/advisories/RUSTSEC-2026-0486.html) |

对照 [Alpine 3.23 main 安全修复库](https://secdb.alpinelinux.org/v3.23/main.json)，记录文件 SHA-256 为 `f566ec6a6e8f207cade118b7823814b50ab26e39ea55cf08d8dc2ef7a3eb228e`。两个架构各 20 个归档、16 个源包，分别使用原生 apk-tools 3.0.14 完成 151 个已发布修复版本的比较。未发现低于这些版本的包。gdbm、libffi、mpdecimal、readline 在本次清单中无对应条目。实验机 QEMU 10.1.5-r0 及其额外依赖按 main 和 [community](https://secdb.alpinelinux.org/v3.23/community.json) 分仓复核。仅覆盖清单已列修复。[Alpine 安全跟踪器](https://security.alpinelinux.org/)可用于跟进其他更新。

```sh
cargo audit --deny warnings
python3 tools/build_guest.py --arch aarch64
python3 tools/build_guest.py --arch x86_64
curl -fsSL https://secdb.alpinelinux.org/v3.23/main.json -o .build/main.json
for arch in aarch64 x86_64; do
  python3 tools/audit_guest.py --database .build/main.json --arch "$arch"
done
```

上面命令使用当前公告库和本机 `apk`。固定基线的摘要和版本适用于本次审计。构建器校验锁文件中的 SHA-256，更新锁文件前另行复核发行方签名、包内数据摘要和归档来源。管理员必须保护受信安装路径，文件哈希检查无法防御特权管理员在检查与打开之间替换文件。

## 自动排空验证

[1269078 的 KVM 回归](https://github.com/aeilot/AgentBox/actions/runs/51239656002/job/158272720498)验证自动排空。三台中已有两台通过重置，第三台发生摘要不一致后，整池退出可发租状态。另一项测试在有在租任务和排队请求时触发同类事件。重启前后，旧的在租命令仍可完成，排队请求被拒，补货停止，旧预留未归零时不能恢复。恢复后只交付新实例。该次运行还通过了系统服务重载与跨 UID 紧急暂停。

## 历史账本复查

[离线工具](../tools/check_ledger.py)复算已提交的换代、跨组交接、槽位归属与 CPU 区间，分别检查有活动预留、故障排空和全部释放的状态。[负向样本](../tests/test_ledger_replay.py)覆盖缺失的序号、重编号后丢失的结算、改变基线或 VMM、重复代次身份、错误承担方、错误 CPU 总值与未测区间。用法及限制见[运维指南](operations/host.md)。

## 生产前仍需验证

- 在实际部署的内核、QEMU、设备和镜像组合上复查 [QEMU 安全支持范围](https://www.qemu.org/docs/master/system/security.html) 和 [Landlock 的覆盖与限制](https://docs.kernel.org/userspace-api/landlock.html)。保留必要的系统更新和双人变更审核。
- 在目标物理机测量内存余量、宿主服务开销、磁盘容量、写放大和断电恢复。按 [cgroup v2 内存归属](https://docs.kernel.org/admin-guide/cgroup-v2.html) 区分物理页与逻辑预留。压力测试没有证明物理介质上的数据已擦除。
- 服务 UID 是共同可信边界。未实现每 VM 独立宿主 UID、全系统调用允许列表或独立硬件证明。继续限制宿主访问、真实凭据和长时间保留的数据。
- 按[运维指南](operations/host.md)演练紧急关闭、升级和回退。新策略仅授予试点主体。出现未知计量、异常跨组身份或未确认清理时阻断新租约，保存私有证据。

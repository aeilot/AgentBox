# AgentBox 1.1 系统设计

## TL;DR

Group 持有预算与数据，Agent 提交工作，Sandbox 提供执行边界，宿主通过有期限的租约把三者关联起来。

[English architecture](architecture.md) · [接口参考](sdk.md) · [宿主操作](operations/host.md)

## 一次请求如何落到宿主

![Group 的逻辑归属、宿主控制面、独立执行面和全局预热池](architecture.zh-CN.svg)

一个项目有 planner、coder 和 tester 三个 Agent。前两个显式同意共享环境，tester 需要独占。宿主可以只分配两台 VM。三人全部离开后，项目依然存在，计算预留可归零。

[BoxLite AI Pipeline](ai-pipeline.md) 的要求不同。coder、reviewer、tester 的批次必须同时获得三台独占 MicroVM。宿主只有两台时，任何角色都不能提前执行。

这两个例子在 1.1 共用同一套对象、准入和记账机制。物理后端是单台 Linux 上的 QEMU/KVM。每个 Sandbox 在这一版都有一台外层 VM。用户管理 Group，宿主管理实例、shim、调度队列和池。

## 对象与归属

| 对象 | 稳定身份与所有者 | 使用权与寿命 |
| --- | --- | --- |
| Group | 已认证主体持有不可变 Group ID。名称在该主体内唯一 | SDK 断开不删除。CPU、内存和调度策略受同一配置版本保护 |
| Agent | 一生属于一个 Group，有逻辑 ID、名称与截止时间 | 名称只在活跃期占用。重用名称不会恢复旧句柄 |
| Execution / Job | 一次命令或可附着的任务 | 命令结束不释放 Agent。任务游标只用于读取输出 |
| Sandbox | 宿主上的实例、物理资源和当前代次 | 同时至多归一个 Group 使用。只有显式共享才允许多个 Agent |
| Lease | 物理租约绑定实例、代次、Group、授权和期限 | 提交整批后才发放使用权。共享成员或会话句柄可先于物理租约失效 |
| Session | 同一 Group 与线程引用下的私有活动环境 | 停放时继续计费。重新领取需要新句柄，不延长硬截止 |
| Daemon | 同一状态目录只能有一个写者 | 持久化决策、准入与故障对账。已建立的命令流由独立 shim 承载 |

[账本结构](../src/bin/agentboxd/schema.sql) 将物理租约记在 `agents`，多成员另记在 `shared_members`，会话引用另记在 `retained`。因此不能用公开 Agent 数量计算宿主开销。

### 资源层级

```text
已认证主体
└─ Group
   ├─ 配置版本、CPU 与内存上限、调度参数
   ├─ 对象、项目版本、命名卷与私有数据块
   └─ 使用权
      ├─ planner ─┬─ 共享租约 ──── S1
      ├─ coder ───┘
      └─ tester ──── 独占租约 ──── S2

Linux 宿主的 cgroup v2 委托子树
├─ control   监督进程、agentboxd、独立截止看护进程
└─ slots
   ├─ S1     shim、QEMU 和该实例的线程
   ├─ S2     shim、QEMU 和该实例的线程
   └─ S3     未出租的全局库存，归宿主池承担
```

每个实例从创建到销毁占用固定叶节点。Linux 已分配内存的归属不会随着进程迁移自动改变。换租通过更新逻辑承担方完成，物理进程留在原叶节点。[Linux 内存归属](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory-ownership) · [systemd 委托](https://systemd.io/CGROUP_DELEGATION/)

### 不同数据的寿命

| 数据 | 提交点 | 离开 Agent 后 |
| --- | --- | --- |
| `/workspace` 和 `/tmp` | 当前 VM 内的文件操作 | 同一环境可见。换 VM 或快照恢复后消失 |
| [对象](../src/bin/agentboxd/artifacts.rs) | Group 的显式 put / remove 事务 | 最多 512 个，总计 8 MiB，受宿主对象预算约束 |
| [工作区](../src/bin/agentboxd/workspace.rs) | 唯一有效写者对预期版本执行 save | 下一台独占 VM 可以检出。未提交改动不会自动保存 |
| [命名卷](../src/bin/agentboxd/volume.rs) | 带版本检查的发布、保存或派生 | 每组最多 16 个，按 128 KiB 数据块在组内写时复制，可封存 |
| [项目归档](../src/bin/agentboxd/workspace/archive.rs) | 固定源版本与摘要，目标验证后原子发布 | 可搬到新 Group。文件不携带原主体授权、进程、端口或 VM 内存 |

应用可以主动保存非零退出产生的改动。连接中断后，先用原请求 ID 核对结果，再读取已提交版本。另一个会话引用、文件名或归档摘要都不能充当授权。宿主分别限制对象、工作区和卷的有效载荷。WAL、索引、审计、备份及临时文件需要另留实际磁盘空间。

## 选择执行边界

隔离要求、同时共享、跨租约复用、数据和网络授权分别判断。先匹配[已批准的规格](../src/bin/agentboxd/catalog.rs)，再检查[组合约束](../src/bin/agentboxd/validate.rs)和凭据。显式要求无法满足时直接拒绝。

| 选择 | 实际边界 | 关键约束 |
| --- | --- | --- |
| `microvm` + `exclusive` | 独立 Guest 内核 | 默认私有。合格的离线规格可以申请全局库存 |
| `shared` | 一台私有 VM 中有多个逻辑 Agent | 同组、同凭据、显式同意，最多八个成员。共用 UID、文件、进程空间和截止时间 |
| `container` | 私有 VM 内由 runc 启动 OCI 任务 | 需专用离线镜像。任务使用 Guest 内核 |
| `gvisor` | 私有 VM 内由 runsc 启动任务 | 需专用离线镜像。额外的系统调用边界会改变兼容性 |
| `auto` | 采用符合已选镜像和规格的边界 | 保留共享、网络、复用和资源要求。不会擅自把独占改为共享 |
| 网络、浏览器或桌面 | 私有 VM 与匹配的专用配置 | 不进入全局池。网络只开放获批的服务通道，默认无网卡 |

共享是同一时刻的协作。停放保留同一使用者的活动状态。全局复用会结束上一份租约，下一位使用者不能继承它。三者的状态机和回执不同。具体参数见 [1.1 使用说明](1.1.md)。

## 生命周期

```mermaid
stateDiagram-v2
    state "Group" as G {
        [*] --> Open
        Open --> Open: resize 或更新调度参数
        Open --> Deleting: 封闭准入
        Deleting --> Deleting: 继续撤权和清理
        Deleting --> Deleted: 本组回执与持久数据清理完成
    }
    state "物理租约" as L {
        [*] --> Binding
        Binding --> Leased: 整批确认
        Binding --> Draining: 中断或拒绝
        Leased --> Draining: 最后成员退出或撤权
        Leased --> Parked: 私有会话交还句柄
        Parked --> Leased: 核实原授权并换发句柄
        Parked --> Draining: 超时或回收
        Draining --> ResetVerified: 原机重置通过
        Draining --> Destroyed: 核实销毁
    }
```

图示为逻辑状态。停放记录附属于仍在 `leased` 的物理租约。实际清退可直接进入 `retiring`。撤权未明时继续占额。[实例状态机](warm-pool.md#状态与交接条件)还区分准备、就绪、重置和隔离。

- **普通 Agent** 的 `stop` 发起撤权。用 `wait_reclaimed(batch_id)` 等待回执。命令成功、额度退还和物理释放是三个不同的时间点。
- **共享成员** 离开时先禁用旧序号，再等待对应通道完成清理。其他成员仍在时，回执可为零销毁、零重置。最后一份回执等待整机销毁。无法确定成员已撤权时清退整台 VM。
- **保留会话** 每次交接都更换公开句柄。过期停放回执只能作用于原停放区间。租约硬截止、空闲上限或内存回收都可能结束会话。`require_existing=True` 禁止静默冷启。
- **Group 删除** 先停止新准入。强制删除会清退本组活动租约，再清理私有数据。已经完成重置的旧实例若又出租，旧组删除不会影响新租户。保留核账所需的历史记录。

## 控制面、执行面与故障恢复

```mermaid
sequenceDiagram
    participant C as SDK
    participant D as agentboxd
    participant L as SQLite WAL
    participant S as shim
    participant V as Guest
    C->>D: spawn_many，固定请求 ID 和规格
    D->>L: 核对授权与额度，整批写入 binding
    D->>S: 配置叶节点、核实代次与期限
    S-->>D: 各实例确认
    D->>L: 整批 leased 与请求结果一起提交
    D-->>C: Agent 句柄
    C->>D: exec，独立请求 ID
    D->>L: 消费命令 ID
    D->>S: SCM_RIGHTS 移交已认证连接
    S->>V: 发送命令
    Note over D: 控制面可以重启
    V-->>S: 输出和结束状态
    S-->>C: 数据流直达调用方
    C->>D: stop 并等待批次回执
    D->>S: 撤权，核实暂停或退出
    D->>L: 结算，记录重置或销毁结果
    D-->>C: 终态回执
```

本地 SDK 经 Unix socket 提交请求。daemon 只把已经授权的数据连接交给 shim。shim 管理 QMP、virtio-serial、流量上限与租期。远程网关另行验证调用方，只提供有限的应用操作。停止整个 systemd 服务会终止执行，重启单一控制面进程则允许已建立的本地流继续工作。

[独立看护进程](../src/bin/agentboxd/guard.rs) 位于叶节点外，持有预打开的 `cgroup.kill`。Linux 严格模式在恢复 vCPU 前登记期限，使用单调与实时时钟，不能通过重连延长硬截止。shim 失联或截止到达时看护进程终止对应叶节点。QEMU 另设父进程死亡信号。

[恢复过程](../src/bin/agentboxd/runtime.rs) 先取得状态目录独占锁，核对宿主启动标识、实例、代次、shim 端点、租约、授权、截止时间及 cgroup。单个 PID 无法证明所有权。

| 事件 | 恢复动作 | 应用下一步 |
| --- | --- | --- |
| 整批已提交但响应丢失 | 同一请求返回已提交的结果 | 保留请求 ID 和原参数。不要为同一批重发新 ID |
| 绑定未完整提交 | 记录失败，撤回整批 | 核对回执后再决定下一批 |
| 命令已交付但结果不明 | 消费记录禁止重放 | 按 `OutcomeUnknown` 处理，核实外部副作用 |
| 交互连接断开 | 可附着任务保留有界输出窗口 | 带游标重连，检查丢失范围与输入权 |
| shim 或 VM 丢失 | 停发该实例，账实不符时隔离并保留占额 | 核对最终销毁和未知 CPU 区间 |
| 带全局库存的宿主重启 | 旧进程和就绪证据失效，持久化暂停 | 清场、复查账本后人工恢复 |
| 共享撤权或保留会话交接中断 | 清退无法核实的私有租约 | 旧句柄失效，从已保存项目或新会话恢复 |

## 宿主容量与 Group 额度

每个实例有固定的 `vᵢ` 个 vCPU 与 `mᵢ` MiB 宿主预留。默认规格是 1 vCPU、512 MiB Guest RAM 和 768 MiB 宿主预留。额外规格将 Guest 与 VMM 开销分开声明。

```text
R = 所有尚未确认释放的实例，含准备中、重置中与退役中
C(i) = (vᵢ, mᵢ)
P = 归宿主承担的实例额度之和
G[g] = 当前归 Group g 承担的实例额度之和
H_used = Σ(i ∈ R) C(i) = P + Σ(g) G[g]

|R| ≤ max_slots
H_used.cpu ≤ host_vcpus
H_used.memory ≤ host_memory_mib
G[g].cpu + 冻结份额 + 本批 vCPU ≤ g.cpu
G[g].memory + 本批宿主预留 ≤ g.memory
```

已预热的 VM 在宿主只预留一次。进入 `binding` 时，整批额度从 P 移至 G。`leased` 发放句柄不重复计费。撤权成功、调度参数恢复并核实时，额度从 G 退回 P。无法核实时维持原承担方。只有销毁确认才能减少 H_used。

### 三台 VM 的一次交接

以下演示同一信任域内的实验快照路径。列值为 vCPU / MiB。单次预热路径会先销毁，释放容量后再补新实例。

| 事件 | 宿主池 P | Group A | Group B | 全机预留 |
| --- | ---: | ---: | ---: | ---: |
| 三台就绪 | 3 / 2304 | 0 | 0 | 3 / 2304 |
| A 整批绑定 | 0 | 3 / 2304 | 0 | 3 / 2304 |
| 两台已撤权，一台仍在排空 | 2 / 1536 | 1 / 768 | 0 | 3 / 2304 |
| 三台均已撤权，重置尚未全部通过 | 3 / 2304 | 0 | 0 | 3 / 2304 |
| 全部通过，B 绑定 | 0 | 0 | 3 / 2304 | 3 / 2304 |
| B 退出且全部销毁 | 0 | 0 | 0 | 0 |

### 调度与计量

- **准入** 按组调度，每组至多八个排队批次。只考虑组内首个请求。候选不足时，其他合格批次可先使用已有库存。主规格按目标补货，其他规格显式预热。详见[调度器](../src/bin/agentboxd/admission.rs)。
- **CPU** 每个叶节点的 `cpu.max` 周期为 100 ms。退还后同组 vCPU 份额冻结 100 ms。权重和每核突发参数仅在有授权时生效。各叶节点周期可错开，不能承诺任意滑动窗口的聚合限速。[Linux CPU 控制器](https://docs.kernel.org/admin-guide/cgroup-v2.html#cpu-interface-files)
- **内存** 预留用于准入，`memory.max` 限制叶节点，`memory.low` 按预留百分比提供尽力保护。宿主可启用 `MemAvailable` 水位，暂停补货并先回收就绪实例、再回收最早停放的会话。活动命令不参与该选择。[压力处理](../src/bin/agentboxd/pressure.rs)
- **调额** `resize` 按预期版本更新未来准入上限。缩容不得低于现有分配。`configure_resources` 只允许获授权的空闲组更换调度参数。绑定时写入并读回，归还时恢复中性参数。
- **核算** 交接时对 `cpu.stat` 连续取差，池与各组分开结算。退役先确认叶节点为空并保存 `final_cpu`，再移除实例和结束预留。读数丢失或倒退时标注未知区间。`memory.current` 采样求和，峰值是观测下界。预留、用量、计费金额不能互换。

## 信任边界与验证

假设 Guest 内运行的代码不可信。宿主管理员、内核、QEMU、镜像构建与审批者、身份系统、daemon、shim 和看护进程受信任。共用环境的成员必须互信。获批的外部服务和远程网关会扩大信任范围。

| 需要保持的性质 | 检查入口 |
| --- | --- |
| 相同 Group 可同时有多个执行边界，物理额度不重算 | [共享测试](../tests/shared.py) · [批次](../tests/pipeline.py) |
| 不同规格按实际 vCPU 与内存求和，换组重置调度参数 | [规格](../tests/profiles.py) · [资源](../tests/resources.py) · [核账](../tests/accounting.py) |
| 保留原使用者与跨组换租相互独立 | [会话](../tests/sessions.py) · [池策略](../tests/policies.py) |
| 旧写者不能提交，卷派生相互独立 | [工作区](../tests/workspaces.py) · [卷](../tests/volumes.py) · [归档](../tests/archives.py) |
| 控制面重启、交接中断和服务关闭有明确结果 | [恢复](../tests/recovery.py) · [中断](../tests/interruptions.py) · [服务](../tests/service.py) |

1.1 不提供 GPU、通用可写宿主挂载、跨主机调度、块级磁盘迁移、I/O 计费或物理残留页证明。高风险多租户部署还需独立评审和目标环境可靠性验证。请结合[安全边界](../SECURITY.zh-CN.md)、[发布检查](qualification.md)和[全局池的停用与恢复](warm-pool.md)决定可用范围。

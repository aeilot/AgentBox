# 从 BoxLite AI Pipeline 迁移到 Group SDK

## 验收目标

两个独立的 Group 各运行一次 BoxLite AI Pipeline。每次使用三台独占 MicroVM，宿主分别核验全局池单次租用和原机重置两种策略。

## 固定对照

基线选取 BoxLite 上游 Git 提交 [`911b1289`](https://github.com/boxlite-ai/boxlite/commit/911b12897b92ffbc34fd0d07bc355cc743e23652) 的 [host.py](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/examples/python/07_advanced/ai_pipeline/host.py#L44-L225)。这是现有可核对的示例，使用固定的 Fibonacci 函数模拟生成代码。它适合验证隔离、消息和回收，无法代表真实模型的等待时长或生产负载分布。

| 上游行为及证据 | 迁移约定 |
| --- | --- |
| [创建三个 Box](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/examples/python/07_advanced/ai_pipeline/host.py#L44-L49)，各 512 MiB | 每次运行由一个 Group 领取三份独占租约，三个角色分别使用不同的 VM，不共享可写卷 |
| [默认 CPU 为 1](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/src/boxlite/src/runtime/constants.rs#L63)，[Guest 限制来自 VM 配置](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/src/boxlite/src/litebox/init/tasks/guest_init.rs#L356-L373) | 每台配置 1 vCPU、512 MiB，额外验证组上限及每台的宿主 CPU 限制 |
| [Python 版本与启动依赖](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/sdks/python/boxlite/orchestration/box_runtime.py#L43-L66) | 基线记录宿主解释器和 cloudpickle 版本。目标镜像按摘要固定，内置 Python 和消息模块，传输自包含的同步函数源码，Guest 无外联 |
| [宿主防护默认配置](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/src/boxlite/src/runtime/advanced_options.rs#L215-L251) | 两侧保持独占 Guest。AgentBox 的宿主限制另行检查。两侧全部防护的等价性尚未经过独立评审 |
| [嵌套请求与事件转发](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/sdks/python/boxlite/orchestration/box_runtime.py#L130-L213) | 保留两个请求方向、逐级回包和完成广播。每次请求等候上限 30 秒 |
| [Guest 事件发送](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/sdks/python/boxlite/orchestration/guest/boxlite_runtime.py#L41-L65) | 保留尽力广播，单独记录路由器看到的终态事件。没有订阅者确认也不能宣称已送达 |

上游在运行时安装 cloudpickle 并注入 Guest 模块。AgentBox 通过语法树提取五个处理器，去除注册装饰器后由 Guest 装载。闭包和任意序列化对象不在兼容范围。两侧镜像、依赖、网络和启动时序均不同，不以该试验比较性能。

512 MiB 是每台 VM 的配置值，客体内核也会消耗其中一部分。单独核对 [Guest 容器的实际限制](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/src/guest/src/container/runner/cgroup.rs#L18-L81)、应用可用内存和宿主开销。三台 VM 的配置合计 1536 MiB，宿主预算还应覆盖 VMM 与辅助进程。

## 一轮的业务时序

![三角色独占 VM 在两轮之间的撤权、核算与回收](pool-handoff.zh-CN.svg)

```mermaid
sequenceDiagram
    participant H as 应用与消息路由
    participant G as Group
    participant P as 宿主全局预热池
    participant C as coder
    participant R as reviewer
    participant T as tester
    H->>G: 一次申请三个独占租约
    G->>P: 按相同配置整批领取
    P-->>G: 三台 VM 绑定并提交
    G-->>H: 三个 Agent 已绑定
    H->>R: 注册处理器并启动
    H->>T: 注册处理器并启动
    R-->>H: ready
    T-->>H: ready
    H->>C: 开始任务
    C->>R: review 代码和断言
    alt 空代码或缺少函数定义
        R-->>C: approved = false
    else 允许送测
        R->>T: test 代码和断言
        T-->>R: passed 和输出或错误
        R-->>C: approved 和结果或原因
    end
    C->>H: pipeline_complete
    H-->>R: 广播结果
    H-->>T: 广播结果
    H->>G: 停止三个角色并归还
    G->>P: 撤权后由宿主销毁补建或重置验证
    H->>G: 查询本批回收结果
    P-->>G: 本批验证与销毁计数
    G-->>H: 仅返回本批结果
```

图中的角色间箭头表示逻辑消息。实际数据由应用路由转发，无需开放 VM 之间的网络。只有 tester 在自己的 Guest 里运行收到的代码和断言。reviewer 只检查空串与 `def ` 子串，不能把它当作安全审计。

## 调用方迁移补丁

[ai-pipeline.patch](ai-pipeline.patch) 针对上述提交。在临时副本应用后与[可执行示例](../examples/ai_pipeline.py)逐字节一致。补丁只修改 `examples/python/07_advanced/ai_pipeline/host.py`。原 BoxLite 工作副本保持不变。

两次调用使用独立进程和不同主体的凭据，各自只能访问自己创建的 Group。[实验控制程序](../tests/pipeline.py)先运行 A，确认 A 完成回收后再运行 B。两个调用方之间不传递句柄、回执或 VM 身份。

| 环境变量 | 调用方 A | 调用方 B |
| --- | --- | --- |
| `AGENTBOX_POOL_STRATEGY` | `replace`（默认）或 `snapshot` | 与 A 相同，需匹配服务能力 |
| `AGENTBOX_TRIAL_SIDE` | `A`，提交一次预热提示 | `B`，直接申请租约 |
| `AGENTBOX_RUN_ID` | 本次调用的唯一 ID，传输重试时保持不变 | 使用新的唯一 ID |
| `AGENTBOX_IMAGE_DIGEST` | 已获批准的公共镜像摘要 | 同一摘要 |
| `AGENTBOX_GROUP_MEMORY` | 含宿主开销的组内存上限 | 独立配置足额预算 |

1. 每个调用方创建自己的 Group，单次租用选择 `reuse="fresh"`，快照试验显式使用 `reuse="global"`。仅 A 调用 `prewarm(count=3)`，成功只表示需求已受理，既不承诺就绪，也不预留容量。
2. 各自通过 `spawn_many` 申请三个独占角色，以 `batch_id` 作为本次请求 ID。`warm="required"` 最多等待 60 秒，禁止降级为冷启动，整批租期为 120 秒。
3. `bind` 在调用方进程中建立本批路由，按请求顺序提供三个角色。沿用五个业务函数及装饰器，只替换客体消息模块的导入。
4. 等待 reviewer、tester 注册处理器后的就绪帧，再启动 coder。读取 coder 的退出状态和已记录的完成事件。正例必须同时满足退出码为零和 `status=success`。
5. 离开 `bind` 时停止并撤销三个角色的租约，包括异常退出。正常返回后调用 `group.wait_reclaimed(batch_id, timeout_s=120)`，快照策略要求本批 `reset_verified=3` 且 `destroyed=0`，单次租用策略要求 `reset_verified=0` 且 `destroyed=3`。超时报告 `CleanupPending`，保留原请求标识供核查。
6. `finally` 通过 `group.delete(force=True)` 清理本次验收创建的 Group。删除只能作用于本组仍持有的资源，已安全归还的池容量与其他组的有效租约均不受影响。

### 应用库必须保证的语义

- 每条命令有可写 stdin、独立 stdout 和 stderr。应用并发读取各通道，等待退出时先处理末尾完整帧。上游 [SimpleBox.exec 会关闭 stdin](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/sdks/python/boxlite/simplebox.py#L413-L435)，直接套用收集结果接口无法承载这套消息交互。
- `agentbox_guest` 的启动包装器在处理器全部注册后发出就绪帧。宿主只向 Guest 下发应用信任的函数定义，绝不在宿主反序列化 Guest 返回的可执行对象。
- 从绑定通道识别发送者，只允许 coder 请求 reviewer、reviewer 请求 tester，以及按请求 ID 原路回复。完成事件只允许来自本轮 coder。限制帧大小、队列和速率，拒绝跨轮、越权和格式错误的消息。
- 将请求 ID、租约代次和响应配对，避免在请求等待期间插入无关事件。`outcome` 读取路由器已经捕获的终态记录。进程退出却缺少完整终态时报告未知，不能推断成功。
- 客体返回值属于不可信业务数据。即使收到 “passed”，也不能据此授权宿主操作或认定测试结果具有独立证明力。

## 两道验收与扩展测试目标

第一道检查每次调用的业务结果与隔离要求。第二道由宿主运维核验同一批 VM 的跨组复用。两份成功的回收报告无法单独证明第二道通过。

| 测试输入或故障 | 应观测的结果 |
| --- | --- |
| 上游原始代码 | tester 运行四条断言，输入 0、1、10、20 分别得到 0、1、55、6765。依次返回 `passed=true`、`approved=true`、`status=success` |
| 空代码或没有函数定义 | reviewer 拒绝，tester 调用次数为零，coder 发布 `failed` 和对应原因 |
| 修改最后一条断言令其失败 | tester 返回失败，reviewer 拒绝，coder 发布 `failed`。即使 coder 退出码为零仍判为业务失败 |
| 缺少独立 VM 能力，或第三台无法绑定 | 无用户任务启动，已预留的实例整批回收，不能改用容器或共享 VM |
| reviewer 等待 tester 时重启 Daemon | 既有通道继续，三台 VM 身份不变，tester 只执行一次。另测应用进程退出，验证截止后回收 |
| 旧租约访问、旧消息延迟到达、A 的删除请求在 B 执行时重试 | B 无法看到 A 留下的标记、凭据、路由和消息。旧租约不能操作 B 的任务，删除重试不影响 B |
| 注入回收异常、预算竞争和删除竞态 | 满足[池的故障矩阵](warm-pool.md)。删除成功后没有归属该组的遗留进程、授权、挂载、专属磁盘或预留 |

### 单次租用验收

在 `--warm-target 3` 的主机上，两个调用进程使用 `reuse="fresh"` 和 `warm="required"`。核对已租出的六台 VMM 启动标识互不相同、代次为零、从未附加基线、全部被销毁。等补货后应有三台从未交给租户的新 VM，累计九次准备、六次销毁、零次重置。`tests/pipeline.py` 同时执行这条路径与下面的快照试验。

### 仅限宿主运维的原机复用验收

在专用 Linux 宿主机上，为该配置设置三台的容量上限。允许初次预热，随后禁止补建，排除其他申请。两次运行使用相同的已批准模板与安全策略，且宿主明确允许这两个主体使用全局池。快照模式要求给两个主体分别签发 `provision --global --allow-snapshot-reuse` 凭据。

| 核验对象 | 必须有的证据 |
| --- | --- |
| 归属与隔离 | 两批申请来自不同 Group、不同授权主体。每批各有三个独立的 VM，整批租期内独占，宿主限制均已生效 |
| 实例连续性 | 核对后台 VM 实例及 VMM 生命周期记录，两批的实例集合相同，未销毁重建或从快照另建。角色可以换位 |
| 重置顺序 | 每台 VM 都先撤销 A 的全部旧权限，经宿主重置验证后，才以新代次、新租约授权给 B。两批归还后共六次验证成功，无租约交叠 |
| 资源对账 | 每次交接都能追溯宿主池与当前组的预留和实际用量，没有重扣或漏记。删除 A 后仍能独立核算 B 的用量 |

运维在受限审计记录中关联两批操作。调用方只能看见自己的批次结果，不能查询其他 Group、实例代次或全局统计。跨组实验只对外报告通过、失败或证据不足及脱敏原因。

后续性能评估需分别记录运行时长、预热成本、领取延迟、回池延迟、峰值内存及空闲驻留成本。两次调用只能验证基本行为，性能分位数需要独立重复试验。

若隔离、结果或清理不达标，保留原 BoxLite 调用路径。先隔离未决实例并确认旧任务结果，再决定是否发起新一轮，避免跨运行时重复执行。

## 实际结果

[源码校验工具](../tools/verify_migration.py)核对固定提交、文件摘要、补丁结果和五个处理器的语法树。唯一归一化项是 Guest 消息模块的导入名。未修改的上游示例在 Apple Silicon 的 BoxLite 0.17.1 运行成功。对照工具从宿主路由器依次观察到 `passed=true`、`approved=true`、`pipeline_complete=success`。

AgentBox 在 Linux AArch64 KVM 上完成两批真实三 VM 验收。审计显示两个不同主体、三条连续 VMM 生命周期、六次撤权后验证、零次销毁或替换。故障测试还覆盖两种拒绝、错误断言、嵌套请求期间重启和第三台绑定无响应。完整环境、复现命令、未覆盖的边界及一次外层虚拟机中断见[验证记录](verification.md)。以上用例不代表两套运行时的全部隔离措施、依赖兼容性或性能已等价。

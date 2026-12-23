# BoxLite 替代路线与开发交接

## TL;DR

先交付逐命令 `cwd` 和 `env`，再让一个真实编程调用方跨租约续写项目。保留默认独占 VM 和现有三角色回归。

## 实施进度

下文保留 1.0 的差距和 1.1 任务验收标准。已交付的参数、限制与升级方式见 [1.1 开发记录](1.1.md)。保留 W0、默认独占和临时目录语义。长测继续暂停。

## 任务依赖

```mermaid
flowchart TD
    T1["T1 命令上下文"] --> T2["T2 目录进出"]
    T2 --> T3["T3 持久工作区"]
    T3 --> T4["T4 首个编程框架迁移"]
    T5["T5 镜像与规格"] --> T6["T6 有状态会话"]
    T1 --> T6
    T5 --> T7["T7 网络与服务"]
    T1 --> T8["T8 交互与重新附着"]
    T4 --> V["按目标业务验收"]
    T5 --> V
    T6 --> V
    T7 --> V
    T8 --> V
    T9["T9 数据搬迁和交付范围"] --> V
    V --> G["生产切换评审"]
```

第一阶段聚焦 T1–T4。T5–T9 按调用方的硬约束选取。若首个客户要求原始 OCI 镜像或不同规格，把 T5 纳入该客户的前置条件，不能用固定 Guest 冒充。生产切换还需通过文末的独立验收。

## T1 让命令知道自己在哪个项目里

**用户故事。** 同一 Agent 先在 `/workspace/src` 带 `COLOR=blue` 运行测试，再回到默认目录执行第二条命令。调用方不需要拼 shell 脚本，第二条命令不能继承临时设置。

建议保留 Python 的 `agent.exec(argv, ...)` 和 `agent.run(argv, ...)`，增加可选关键字 `cwd`、`env`。Rust 保留原 `exec`，另提供带选项的入口。CLI 可用 `--cwd` 和可重复的 `--env KEY=VALUE`。以下为**目标接口**，v1.0.0 尚不支持。

```python
async def check_context(agent):
    made = await agent.run(["mkdir", "-p", "src"])
    assert made.code == 0
    probe = ["python3", "-c", "import os; print(os.getcwd(), os.getenv('COLOR'))"]
    first = await agent.run(probe, cwd="/workspace/src", env={"COLOR": "blue"})
    second = await agent.run(probe)
    assert first.code == second.code == 0
    assert first.stdout == b"/workspace/src blue\n"
    assert second.stdout == b"/workspace None\n"
```

### 最小行为契约

- 省略时保留 v1 行为。首版只接受 Guest 内 `/workspace` 下已有的绝对目录，含根目录本身。实际解析结果必须仍在授权目录内。失败时不得改到默认目录继续执行。
- 从 Guest 固定基线构造每次调用的环境，禁止继承 daemon 或 SDK 进程的环境。首版可保留系统变量，只开放明确约定的应用键。列出键、值、总字节上限与重复键规则。不要在日志、错误和审计中记录值。
- argv 保持参数边界。继续使用直接启动、单活动命令、现有期限、流量限制和取消语义。普通退出码、配置拒绝、执行中断和 `OutcomeUnknown` 必须可区分。
- 旧客户端继续使用新宿主。新客户端调用旧宿主时，无新参数可照常执行，要求新语义则在执行前失败。重试不得删除不兼容字段，也不得换一个请求 ID 重发结果未知的命令。

### 从哪里改

| 顺序 | 代码入口 | 改动与验证点 |
| --- | --- | --- |
| 1 | [Python SDK](../sdk/python/agentbox/group.py)、[Rust SDK](../src/client.rs)、[CLI](../sdk/python/agentbox/cli.py) | 先写 W1 的接口和真实 Guest 回归。验证默认路径、覆盖、隔离、错误码和参数边界。CLI 不介入命令字符串解释 |
| 2 | [公开协议](../src/protocol.rs)、[能力查询与接单](../src/bin/agentboxd/api.rs)、[输入校验](../src/bin/agentboxd/validate.rs) | v1 拒绝未知请求字段。建议通过 `info` 显式告知能力，空选项沿用旧消息。公开 Rust 枚举的构造和穷尽匹配也要检查源码兼容性 |
| 3 | [请求去重](../src/bin/agentboxd/store.rs)、[shim 的 Control::Run](../src/bin/agentboxd/shim.rs) | 请求指纹应覆盖新语义，环境键排序稳定。空选项保留旧指纹，同 ID 改参数不得再次执行。保持先消费请求记录、再交付命令的顺序。校验大小应包含所有新增字段 |
| 4 | [Guest 启动与消息](../guest/guest.py)、[主客握手](../src/bin/agentboxd/vm.rs) | `Supervisor.launch` 当前固定目录与环境。把选项送到本次子进程，保留 epoch 和 execution 校验。公开协议 v1 与内部 Guest 协议 v4 各自处理兼容性 |
| 5 | [构建器](../tools/build_guest.py)、[镜像锁](../guest/digests.json)、[安装包校验](../tools/verify_release.py) | 修改 Guest 后在两个架构重建并复核摘要。旧 Guest 无法识别选项时必须拒绝，避免新 daemon 配旧镜像时静默忽略 |
| 6 | [SDK 测试](../tests/test_sdk.py)、[Guest 测试](../tests/test_guest.py)、[客户端集成](../tests/clients.py)、[故障回归](../tests/lifecycle.py) | 测试两代客户端、环境不泄漏、目录不存在、取消、控制面重启和重复请求。确认无残留命令及额外计费 |

**退出条件。** W1 的约定子集在两个 SDK 和 CLI 上通过。项目目录之外的路径、任意身份切换与 PTY 明确列为未支持。提交新的能力说明、兼容性表、镜像变更和回退步骤，W0 仍通过。

## T2 到 T4 交付可接续的离线编程环境

### T2 在一次租约内复制目录 · W2

- 先做应用路径与 Guest 工作目录间的双向字节传输。文件由 SDK 所在进程读写，daemon 不代替调用方按任意宿主路径取文件。保留默认无宿主挂载。
- 复用[已有字节流](../sdk/python/agentbox/transport.py)和[背压机制](../src/bin/agentboxd/shim.rs)，先量明数据上限。目录条目、单文件、总大小、并发与临时空间均要有界。定义路径、覆盖和失败回收。
- 在[CLI 集成测试](../tests/cli.py)旁增加 W2。校验目录布局、零字节、二进制文件、取消、满盘和重复导出。单次传输无需改 Group 对象上限，不承诺停机后保留。

### T3 把工作区寿命绑定到 Group · W3

- **所有权。** 工作区默认关闭。启用后由 Group 管理持久版本，首版采用一个写租约。交接时附带版本号，过期写者不能覆盖新版本。多个 Agent 的临时目录仍相互独立。
- **提交点。** 先支持显式保存和恢复。接入框架时，调用方拿到“已保存”的结果前，必须已提交完整版本。非零退出也可能写文件。分别规定非零退出、超时、取消、断电后哪些改动可见。
- **账单。** 项目文件、临时写入、旧版本、回收中空间分别计量。工作区磁盘预算独立于[小对象预算](../src/bin/agentboxd/artifacts.rs)。写入失败不多扣，删除完成前不提前释放实际占用，保留清理空间。
- **恢复。** 复用[账本](../src/bin/agentboxd/schema.sql)、[生命周期](../src/bin/agentboxd/runtime.rs)和[离线核对](../tools/check_ledger.py)。若新增外部文件，必须同步更新[备份恢复](../tools/backup_ledger.py)，验证“数据库与文件来自同一版”。禁止将用户内容写进全局池基线。

**退出条件。** W3 现状脚本在默认模式仍通过。持久模式用第二个进程、同一授权和新 VM 读回文件。另一个 Group 读不到。测试写入中断、版本冲突、强制删除、满盘和恢复后的用量。

### T4 迁移一个真实编程框架 · W1–W3

首选 [Pydantic AI 的 WorkspaceBackend](https://github.com/pydantic/pydantic-ai/blob/8b126206ad268d6d5c6a7a5247a8ea6844d33064/src/pydantic_ai_harness/pydantic_ai_harness/boxlite_sandbox/_backend.py#L390-L457)。它的[默认配置](https://github.com/pydantic/pydantic-ai/blob/8b126206ad268d6d5c6a7a5247a8ea6844d33064/src/pydantic_ai_harness/pydantic_ai_harness/boxlite_sandbox/_capability.py#L36-L57)关闭外联，默认目录为 `/workspace`。这使文件和命令语义可以先独立验收。

| 框架行为 | 建议映射 | 不得遗漏的差异 |
| --- | --- | --- |
| 首次创建、按 `WorkspaceRef` 重开、销毁 | 调用方作用域内的引用映射到 Group ID 和工作区。独立检查主体和所有权 | 释放 Python 句柄只结束本次使用。显式销毁才删除持久项目。取消首次创建后不得留下无主资源 |
| `run`、文件编辑与结果 | 直接调用 Group SDK。每个写会话独占一个租约，保存后再确认 | 核对 argv、cwd、env、超时前已读输出、输出上限和退出码。不能从 `OutcomeUnknown` 推断“没执行” |
| 对照测试 | 复用[原框架真实测试的断言](https://github.com/pydantic/pydantic-ai/blob/8b126206ad268d6d5c6a7a5247a8ea6844d33064/tests/harness/boxlite_sandbox/test_boxlite_live.py#L65-L164)，从外部应用安装 wheel 运行 | 固定 Guest 不等于上游 Alpine 或用户指定镜像。按镜像、桌面、网络等能力分别标出跳过项 |

**退出条件。** 应用层只需选择新的后端，完成写文件、运行失败测试、修复、释放、重开、复测和销毁。给出原调用方差异、两侧运行记录和恢复 BoxLite 的操作。只跑自写 SDK 示例不能关闭 T4。

## T5 到 T9 按目标客户选取

| 任务 | 实施入口与约束 | 验收与停止条件 |
| --- | --- | --- |
| T5 多镜像与多规格 · W4 | 从[配置](../src/bin/agentboxd/config.rs)、[匹配](../src/bin/agentboxd/admission.rs)、[记账](../src/bin/agentboxd/store.rs)、[cgroup](../src/bin/agentboxd/limits.rs)入手。先支持批准的摘要与离线镜像，再评估在线拉取 | 在同一宿主混跑两种镜像与规格，校验实际 vCPU、Guest 内存和宿主预留。不同架构、镜像、规格、网络或复用策略不能误领同一库存 |
| T6 原用户保留会话 · W5 | 参考 [DeerFlow](https://github.com/bytedance/deer-flow/blob/46748a72e9219a0ea181f5932741837a9da3ba2d/backend/packages/harness/deerflow/community/boxlite/provider.py#L451-L483)。映射用户、线程、Group、Agent 与租约期限。保留期间持续计入原 Group，禁止进入全局可租池 | 验证同作用域恢复、跨用户隔离、重新连接、配额紧张时的淘汰和硬截止。原 VM 已销毁时明确告知冷启动 |
| T7 受控网络和服务 · W6 | 从[配置校验](../src/bin/agentboxd/validate.rs)和 [VM 设备](../src/bin/agentboxd/vm.rs)入手。先区分宿主拉取、Guest 出站、入站转发。保持默认离线。仅新建私有 VM 试验 | 分项验证撤权和关闭。若需要守护进程，先完成 T8 对应生命周期。不能证明连接和授权已清理时，不允许该配置跨组复用 |
| T8 交互和执行重连 · W7 | 扩展 [shim](../src/bin/agentboxd/shim.rs)与[传输层](../sdk/python/agentbox/transport.py)。区分 Agent 句柄、执行 ID 和输出游标。明确丢失区间和输入所有权 | 断线续接不重跑，租约结束立即失效。信号、TTY、窗口大小和长驻服务各有测试。不能为后台服务直接移除原有子进程回收 |
| T9 数据搬迁与分发 · W8–W9 | 先做可校验的项目导出、导入和回退，再按调用方优先级评估语言适配、macOS、远程服务、浏览器和桌面 | 每个平台和接口保留单独验收表。迁移工具应先演练到新目录，保留原数据，不能把 agentboxd 的本地 socket 直接发布为远程接口 |

T5 最容易漏掉的是容量模型。v1 的[配置](../src/bin/agentboxd/config.rs)按同规格槽位算容量，[Group 用量](../src/bin/agentboxd/store.rs)用已计费槽位数表示 CPU。两台 1 核 VM 和一台 2 核 VM 的槽位数不同。多规格准入必须按实际 CPU 和预留内存求和，保留整批成功或整批失败的事务边界。

镜像验收建议先对照 OCI 的[平台选择](https://github.com/opencontainers/image-spec/blob/v1.1.1/image-index.md)、[分层文件语义](https://github.com/opencontainers/image-spec/blob/v1.1.1/layer.md)和[进程默认值](https://github.com/opencontainers/image-spec/blob/v1.1.1/config.md)。可信 Guest 启动链与应用镜像分开管理。未支持的入口、用户和挂载要求必须显式拒绝。

## 验证与回退

### 常规开发检查

从仓库根目录执行。离线校验样例时按[基线方法](boxlite-workloads.md#基线怎么读)设置 `BOXLITE_SRC`。

```sh
set -eu
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
cargo test --locked --no-default-features --lib
python3 -m unittest discover -s tests -p 'test_*.py'
python3 tools/verify_migration.py --upstream "$BOXLITE_SRC/examples/python/07_advanced/ai_pipeline/host.py"
```

按[贡献指南](../CONTRIBUTING.md#exercise-real-vms)在专用 Linux KVM 主机运行 `tests/run.py`，再运行 `tests/service.py`。新增套件要接入 [tests/run.py](../tests/run.py) 或说明独立运行方式。宿主升级、安装包与服务切换的检查见 [CI](../.github/workflows/ci.yml)。长测继续暂停。

### 生产切换的独立门槛

1. **功能。** 固定调用方、版本和输入，提交 W0 与所选业务用例的[验收记录](boxlite-workloads.md#每次迁移要交付的记录)。把改变的业务行为交给调用方确认。
2. **隔离与回收。** 按部署目标完成独立评审。保留旧句柄拒绝、撤权确认、失败隔离、资源归属和恢复检查。早期首次快照恢复超时根因仍未确定，快照限同一信任域实验。
3. **容量与可靠性。** 同机同负载分别记录冷启动、预热命中、等待、命令、回收和补货的 p50/p95/p99，以及内存峰值、成功率和每次成功任务的资源成本。分别列出样本量和未知 CPU 区间。由部署方提前约定 SLO，未授权前不启动[长时计划](endurance.md)。
4. **回滚。** 先用隔离测试数据分别跑两侧，切换时冻结原工作区写入并校验导出。小范围启用新后端，出错即停止新增租约，核对在途命令和新增文件后再恢复旧后端。禁止双侧重复执行有外部副作用的命令。

[0.2 到 1.0 的账本回滚](../deploy/INSTALL.md#upgrades-and-recovery)只涉及 AgentBox 版本升级。跨产品回退要另做应用引用、文件和未完成命令的对账。

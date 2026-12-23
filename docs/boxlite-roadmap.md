# BoxLite 迁移实施与回退

## TL;DR

T1–T9 均有实现和可运行用例。按业务需要选取[验收场景](boxlite-workloads.md)，保留原后端，直到业务结果、资源回收和回退路径都能复现。

## 实施进度

[原始任务与退出条件](https://github.com/aeilot/AgentBox/blob/f311576/docs/boxlite-roadmap.md) · [1.1 行为和示例](1.1.md) · [尚有差异的调用](boxlite-gap-analysis.md)

| 任务 | 1.1 的交付和源码入口 | 关键约束 |
| --- | --- | --- |
| T1 命令上下文 | [协议](../src/protocol.rs)、[Guest](../guest/guest.py)、Python、Rust 和 CLI | `cwd` 与 `env` 只在本次生效，旧宿主不能忽略新字段 |
| T2 文件交换 | [Python 编码](../sdk/python/agentbox/tree.py)、[Rust 编码](../src/tree.rs)、[复制](../tests/files.py) | 二进制完整，单次发布，目标不覆盖，目录无链接 |
| T3 工作区 | [宿主事务](../src/bin/agentboxd/workspace.rs)、[版本与配额测试](../tests/workspaces.py) | 一个活动写者，按版本发布，控制面重启后只见完整版本 |
| T4 编程框架 | [Pydantic AI](../sdk/python/agentbox/pydantic_ai.py)、[相同程序](../examples/workspace_migration.py) | 保留失败命令产生的有效修改。释放后按项目引用在新机复测 |
| T5 镜像与规格 | [准入目录](../src/bin/agentboxd/catalog.rs)、[OCI 构建](../tools/oci_layout.py)、[受控下载](../tools/fetch_oci.py) | CPU 与内存按实际预留求和，整批准入，只用精确匹配的库存 |
| T6 活动会话 | [会话回归](../tests/sessions.py)、[DeerFlow 适配](../sdk/python/agentbox/deerflow.py) | 同主体、凭据与线程才能续领。归还旧句柄立即失效，原 Group 继续计费 |
| T7 服务与网络 | [授权与转发](../src/bin/agentboxd/network.rs)、[Guest 桥接](../guest/bridge.py) | 仅私有 VM。分别验收入站、出站和撤权，禁止归入跨组池 |
| T8 交互与重连 | [执行监督](../guest/guest.py)、[PTY、信号和游标](../tests/jobs.py) | 断线续接不重新执行，输入权轮换，超出保留窗口会显式报缺口 |
| T9 数据与客户端 | [文件归档](../src/bin/agentboxd/workspace/archive.rs)、[语言绑定](bindings.md)、[远程](../tests/remote.py)与[图形环境](../tests/visual.py) | 分开验收数据层、平台与语言。当前归档只搬项目文件，版本号和摘要另行核对 |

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

## 如何演练一次业务切换

1. 在独立测试目录固定原调用方、输入、依赖和输出摘要。先重跑原后端。需要三角色隔离时使用 [AI Pipeline](ai-pipeline.md)。
2. 复制输入到新 Group。选择[兼容适配器](1.1.md#migrate-python-command-callers)或原生接口。应用依赖进程时按用户线程保留 VM，只依赖文件时发布项目版本。
3. 在新后端比较业务结果、异常与超时、释放和再次领取、峰值用量和回收凭据。混合拓扑另跑[三 Agent 两 VM](../examples/mixed_group.py)。它不替代 W0。
4. [导出并验证项目](1.1.md#move-to-a-new-group-and-test-a-rollback)，在独立目录演练回退，核对新产生的文件。两侧禁止同时执行有外部副作用的业务。
5. 切换时保留原后端可恢复的状态和应用引用。出现结果不明时暂停新请求，按执行 ID、账本和文件版本对账。原系统不理解 AgentBox 的引用和归档格式。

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
3. **容量与可靠性。** 同机同负载分别记录冷启动、预热命中、等待、命令、回收和补货的 p50/p95/p99，以及内存峰值、成功率和每次成功任务的资源成本。分别列出样本量和未知 CPU 区间。已有[同机短测](latency.md)，由部署方提前约定 SLO，未授权前不启动[长时计划](endurance.md)。
4. **回滚。** 先用隔离测试数据分别跑两侧，切换时冻结原工作区写入并校验导出。小范围启用新后端，出错即停止新增租约，核对在途命令和新增文件后再恢复旧后端。禁止双侧重复执行有外部副作用的命令。

[0.2 或 1.0 升至 1.1 后的账本回滚](../deploy/INSTALL.md#upgrades-and-recovery)只涉及 AgentBox 版本升级。跨产品回退要另做应用引用、文件和未完成命令的对账。

# AgentBox 距离替代 BoxLite 还有多远

## TL;DR

AgentBox 已迁移官方三角色 AI Pipeline。下一步应让一个真实编程 Agent 在换 VM 后继续修改同一份项目，同时保留独占隔离与准确计费。

## 现在可以切换哪些业务

以 2026-12-23 的 [AgentBox v1.0.0](https://github.com/aeilot/AgentBox/releases/tag/v1.0.0) 和 [BoxLite v0.17.4](https://github.com/boxlite-ai/boxlite/releases/tag/v0.17.4) 为准。代码基线分别为 [801d7ca](https://github.com/aeilot/AgentBox/tree/801d7ca2ad5963b8e96ba101b66360bb27ed966e) 和 [a5002de](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md)。下文比较可观察行为。版本号、功能数量和不同机器上的启动时间都不能证明替代程度。

| 调用方的要求 | 今天的判断 | 判定依据 |
| --- | --- | --- |
| 专用 Linux 主机，离线命令，接受固定 Guest 和 SDK 改造 | 可小范围迁移 | 默认每个 Agent 独占一台 VM。可传二进制流、取退出码、保存小对象 |
| 官方 AI Pipeline，coder、reviewer、tester 各占一台 VM | 已完成指定迁移 | [迁移补丁](ai-pipeline.md)保留五个处理函数。宿主路由、镜像、依赖和消息装载方式有变化 |
| Agent 改仓库，停止后再开，继续运行测试 | 仍有阻塞 | 已实测同一 Group 换租约后文件消失。要补命令上下文、目录传输和持久工作区 |
| 指定 OCI 镜像、在线装包、长期服务、远端浏览器或原有 SDK 零改动 | 保留原运行时 | 这些调用依赖 v1 没有的接口、设备或运行环境 |
| 面向互不信任的外部生产租户 | 暂不切换 | [部署边界](../SECURITY.zh-CN.md)限定受控主机。独立评审和长时验收仍未完成 |

[1.1 实施顺序](boxlite-roadmap.md) · [逐项验收和可复现示例](boxlite-workloads.md) · [当前交付记录](qualification.md)

## 最容易误判的三种状态

1. **项目状态。** Pydantic AI 的[真实 VM 测试](https://github.com/pydantic/pydantic-ai/blob/8b126206ad268d6d5c6a7a5247a8ea6844d33064/tests/harness/boxlite_sandbox/test_boxlite_live.py#L132-L146)写入 `kept.txt`，释放后按引用重开并要求读回。AgentBox 的 `Group.open` 能重新访问已提交对象，v1 的 `/workspace` 是 [128 MiB tmpfs](../guest/init)。应用要自动接续文件仍缺一层。
2. **同一用户的活动会话。** DeerFlow 在 [release](https://github.com/bytedance/deer-flow/blob/46748a72e9219a0ea181f5932741837a9da3ba2d/backend/packages/harness/deerflow/community/boxlite/provider.py#L532-L560) 时保留运行中的 VM，按[用户与线程](https://github.com/bytedance/deer-flow/blob/46748a72e9219a0ea181f5932741837a9da3ba2d/backend/packages/harness/deerflow/community/boxlite/provider.py#L203-L222)重新领取。同一会话若需要保留进程，必须持续绑定原租约、计费并设置到期规则。只还原文件无法恢复进程。
3. **跨 Group 的干净库存。** AgentBox 的 `fresh` 只使用从未出租的预热 VM。实验性 `snapshot` 回到租户进入前的基线，用于清除上一轮状态。把任一用户的工作快照交给下一 Group 会破坏这条边界。见[池策略和记账](warm-pool.md)。

下图只展示全局池内的租约。虚线是建议新增的项目持久化路径，现有小对象 API 仍可独立使用。

```mermaid
flowchart LR
    G["Group A · 配额与对象"] --> O["已提交的小对象"]
    G -.-> W["项目工作区 · 版本 n"]
    W -. "按授权载入" .-> L["独占租约 A"]
    L -. "持久化改动" .-> N["项目工作区 · 版本 n+1"]
    L --> R["撤权并结算"]
    R --> D["销毁并补新机"]
    R --> S["实验性恢复与验证"]
    S -->|失败| Q["隔离并阻止新全局租约"]
    S -->|通过| P["通过准入检查的宿主库存"]
    D --> P
    P --> B["Group B 的独占租约"]
```

**保留项目、保留进程和清洁回池是三份不同的承诺。** 对照[运行时对象模型](runtime.md)，Group 持有项目，Agent 使用资源，Sandbox 限定执行边界。新增能力应保留这三个职责。

## 能力差距与影响

这里区分 BoxLite 的本地库、独立服务和云端功能。上游文档或实现只证明存在相应路径，不能代替同一环境下的运行记录。

| 维度 | BoxLite 调用方可依赖的行为 | AgentBox v1 现状及迁移影响 |
| --- | --- | --- |
| 接入与部署 | [本地嵌入、CLI、独立服务、云端部署](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L36-L154) | [必须安装宿主服务](../deploy/INSTALL.md)，应用用本机 Unix socket 和凭据。无权部署服务的嵌入式应用无法原样切换 |
| 命令执行 | [逐次 env、cwd、user、限时与输出策略](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/sdks/python/boxlite/simplebox.py#L338-L366) | [Exec](../src/protocol.rs) 传 argv 和秒级期限。支持流、退出码、取消。[Guest](../guest/guest.py) 固定用户、环境和目录。切换项目子目录、命令级环境覆盖需要接口扩展 |
| 文件与目录 | [双向拷贝](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/copy_files.py#L51-L87)与[目录挂载](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/mount_host_dir.py#L45-L89)是不同契约 | [Group 对象](../src/bin/agentboxd/artifacts.rs)单项 128 KiB、每组 512 项且合计 8 MiB。可自行走 stdin，缺目录语义、持久工作区与实时卷。把对象上限调大仍不能同步目录 |
| 镜像与依赖 | [镜像及根文件系统](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/src/boxlite/src/runtime/options.rs#L1206-L1234)、[仓库配置](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/guides/image-registry-configuration.md)、[CodeBox 装包](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/01_getting_started/run_codebox.py#L39-L60) | [构建器](../tools/build_guest.py)生成固定内核与 initramfs。单个 daemon 接受一个受信摘要，无法按请求启动 `python:3.12-slim`、Node 或自定义工具链 |
| 资源规格 | [CPU、内存、磁盘可配置](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L223-L236)，分数 CPU 有平台和 jailer 限制 | [准入检查](../src/bin/agentboxd/validate.rs)固定每台 1 vCPU、512 MiB，默认宿主预留 768 MiB。`Group.resize` 调整准入预算，不能把一台 VM 变为 2 核 |
| 网络与服务 | [出站策略](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/network_allowlist.py#L50-L89)、[TCP 映射](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/forward_ports.py#L21-L47)、[受控请求凭据](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L28-L34) | [QEMU 配置](../src/bin/agentboxd/vm.rs)无网卡，Guest 无法联网拉代码或提供 HTTP 服务。宿主取依赖与 Guest 获得外联权限需分开评估 |
| 执行会话 | [列举、重新连接运行中的命令](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L394-L410)、[PTY 与尺寸调整](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L578-L599) | [shim](../src/bin/agentboxd/shim.rs)每台单活动命令。已建流可跨控制面重启。断开的客户端拿回 Agent 句柄后，不能按执行 ID 续接原输出。后台服务也受命令结束时的子进程回收限制 |
| 生命周期与数据搬迁 | [选择停机保留和脱离父进程](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/src/boxlite/src/runtime/options.rs#L435-L475)、[克隆与导入导出](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/03_lifecycle/clone_export_import.py#L18-L112) | [租约](../sdk/python/agentbox/group.py)最长 3600 秒。Group 可重开。[账本备份](../tools/backup_ledger.py)保留业务对象和记录，无法导入 BoxLite 磁盘或恢复进程 |
| 快照与检查点 | [托管 checkpoint](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L81-L95)依赖服务端。本地[带内存导出有明确限制](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L383-L392) | [池快照](../src/bin/agentboxd/vm.rs)只供内部清洁复用。调用方没有保存、克隆和恢复其业务环境的接口 |
| SDK 与平台 | [Python、Node.js、Go、Rust、C 与 REST](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L162-L172)，[平台列表](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L237-L252)包含 Apple Silicon 与带 KVM 的 WSL2 | Python 异步 SDK、Rust SDK、CLI。发布包为 Linux x86-64、AArch64，macOS HVF 仅开发验证。现有 `import boxlite`、同步客户端、远程调用都需单独迁移 |
| 专用 Agent | [Playwright 浏览器](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/05_browser_desktop/automate_with_playwright.py#L29-L58)依赖浏览器环境和可达端点 | 现有 [Python 路由](../sdk/python/agentbox/orchestration.py)可传自包含函数和消息。浏览器、桌面、交互终端、任意闭包与长期服务需另验 |

## Python 调用该怎么迁

先按调用方需要的行为选映射。下面的 AgentBox 入口均已存在，具体工作区与会话语义仍需按用例补齐。

| BoxLite 用法 | AgentBox v1 入口 | 需要保留的区别 |
| --- | --- | --- |
| `async with SimpleBox(...)` | 持久项目用 `Group.create/open`，临时计算用 `async with group.lease(...)` | 退出租约会回收 VM。只有确实要丢弃项目时才删除 Group |
| `await box.exec(cmd, *args)`，使用 `SimpleBox` | `await agent.run([cmd, *args])` | [上游结果](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/sdks/python/boxlite/exec.py#L19-L37)是 `exit_code` 和两路文本。[本地结果](../sdk/python/agentbox/transport.py)是 `code` 和两路 bytes。文本解码策略归适配器，二进制文件按原字节传递 |
| 原生 `Box.exec` 返回执行句柄 | `await agent.exec(argv)`，随后读写流并 `wait` 或 `collect` | 显式关闭 stdin。取消等待与取消命令是两件事。不得把重新执行伪装成恢复旧流 |
| `runtime.get(id)` | `Group.open(id)` 加 `group.agent(agent_id)` | 两个 ID 分别代表项目和活动租约。取回 Group 不会自动启动原磁盘，也不会恢复已过期 Agent |
| `box.stop()` 与删除 | `agent.stop()`、`group.wait_reclaimed(batch_id)`、`group.delete()` | 停止使用、确认回收和删除项目可分别发生。适配器需要明确哪个操作由谁触发 |

## 哪些差异值得保留

| 选择 | 得到什么 | 代价和决策 |
| --- | --- | --- |
| 保留 Group-first，由适配器翻译特定调用方 | 配额、持久数据、租约与隔离分别演进 | 需要改调用方。先验证 Python 工作区后端，确有零改动需求再维护指定版本的兼容层 |
| 先做受限目录复制与项目版本 | 无需暴露宿主目录，容易界定一次写入何时生效 | 额外拷贝，无法满足实时双向挂载。把挂载列作独立能力 |
| 保留 Host Daemon 和默认私有执行 | 统一库存、跨组准入、撤权、审计和回收 | 不能满足纯嵌入场景。优先简化安装和诊断，保留原运行时作为这类应用的选择 |
| 暂缓新 VMM、容器、共享执行、GPU、跨机调度 | 先消除实测的迁移阻塞 | 这些方向需由具体工作负载驱动。更换 VMM 本身不能补齐文件、环境或 SDK 语义 |

## 如何判定替代完成

- **工作负载替代。** 同一调用方、同一输入和原隔离要求下，业务输出、失败行为、状态保留、回收和回滚均有对照记录。逐个公布通过的场景。
- **接口兼容。** 只有调用方原代码及其契约测试无需修改便能运行，才可对该版本、语言和方法集合声明直接兼容。当前无此结论。
- **生产切换。** 在已选宿主、负载和信任范围内完成运维验收、独立评审和约定的持续负载验证。现有[短测](https://github.com/aeilot/AgentBox/actions/runs/51254199644)不能推导长期故障率或相对性能。

若仅需要离线编程 Agent，可把第一项限定在该业务范围内。若声称全面取代 BoxLite，还需逐项覆盖客户实际依赖的部署方式、接口、平台和状态迁移路径。

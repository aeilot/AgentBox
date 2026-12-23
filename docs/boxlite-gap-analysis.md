# AgentBox 1.1 能接替哪些 BoxLite 工作负载

## TL;DR

官方 AI Pipeline、跨 VM 续写项目和同一用户续领活动会话已有可复查的迁移路径。依赖实时挂载、任意镜像、完整虚机快照或原 SDK 零改动的应用仍需保留原后端。

## 现在可以切换哪些业务

比较基准为 [BoxLite v0.17.4](https://github.com/boxlite-ai/boxlite/tree/a5002debdb2d0a0ac82a0cb8117b24aef0128225) 的指定调用和 AgentBox 1.1 的行为。表内“迁移”指在受控 Linux KVM 主机上完成指定业务适配。[1.0 原始差距](https://github.com/aeilot/AgentBox/blob/f311576/docs/boxlite-gap-analysis.md)保留了开发前的判断。

| 调用方 | 1.1 结论 | 需要改变什么 |
| --- | --- | --- |
| 官方 AI Pipeline | [五个处理函数](ai-pipeline.md)保留，coder、reviewer、tester 各占一台 VM | Group 批量准入，宿主路由消息，按锁构建 Guest |
| Pydantic AI 编程任务 | [同一多文件程序](1.1.md#reproduce-the-framework-comparison)在两个后端的退出码都为 `1 → 19 → 0`，最终文件摘要相同 | 选择工作区适配器，保存项目引用，再开时得到新 VM |
| DeerFlow 用户线程 | [真实上游租约管理器](../tests/retention_provider.py)通过双用户、并发持有、保留与重开检查 | 配置已认证用户到 Group 的映射，处理超时后冷启动 |
| Python 命令、目录复制和列举 | [21 个选定场景](../tests/compatibility.py)经改造通过 | 改导入，绑定 Group 与镜像摘要，调整路径与覆盖策略。只列出当前适配器持有的活动实例 |
| 部署给互不信任的外部租户 | 暂不切换 | [部署边界](../SECURITY.zh-CN.md)要求受控环境。独立评审和长时验收仍未完成 |

[实施与回退](boxlite-roadmap.md) · [逐项验收](boxlite-workloads.md) · [发布证据](qualification.md) · [接口与限额](1.1.md)

## 最容易误判的三种状态

| 需求 | 持有者和恢复方法 | 释放之后 |
| --- | --- | --- |
| 继续编辑文件 | Group 保留已提交项目或卷。`group.workspace` 在新 VM 中检出项目 | 文件可恢复，`/tmp`、进程和未提交修改消失 |
| 保持同一运行环境 | 同一 Group 和凭据按线程领取 `open_session`，停放时继续计费 | 停放不是回池。超时、主动回收或主机故障后需辨别冷启动 |
| 让下一 Group 快速开始 | 宿主管理未出租的 `fresh` 库存，或在同一信任域内使用实验性 `snapshot` | 必须先撤权、结算。旧租户的执行状态没有任何业务恢复入口 |

![项目、共享 Agent 和全局库存的归属](architecture.zh-CN.svg)

[系统抽象](runtime.md)解释共享时的边界与计费。[池交接](warm-pool.md)说明何时销毁、何时可验证重置，以及失败时如何暂停全局租约。

## 能力差距与影响

上游各链接分别指向本地实现、服务或云端功能。每项只说明对应调用的依赖。没有在同一硬件上做跨产品性能比较。

| 维度 | BoxLite 调用方可依赖的行为 | AgentBox 1.1 的迁移边界 |
| --- | --- | --- |
| 接入与部署 | [本地嵌入、CLI、独立服务、云端部署](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L36-L154) | 本地 [Daemon](../deploy/INSTALL.md) 统一准入。可选 [mTLS 网关](1.1.md#run-a-scoped-remote-command)只开放获准项目的短命令。需自行部署服务，没有内嵌启动或托管控制面。 |
| 命令执行 | [逐次 env、cwd、user、限时与输出策略](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/sdks/python/boxlite/simplebox.py#L338-L366) | [上下文](1.1.md#one-command-one-context)支持逐命令目录和环境覆盖、分开的二进制流与取消。目录限 `/workspace`，普通租户使用 UID 65534。 |
| 文件与目录 | [双向拷贝](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/copy_files.py#L51-L87)与[目录挂载](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/mount_host_dir.py#L45-L89)是不同契约 | [双向复制](1.1.md#move-a-project-into-and-out-of-one-lease)保留普通目录树，单文件 8 MiB、整树 16 MiB，禁止覆盖和链接。工作区和写时复制卷通过显式版本发布，不提供实时宿主挂载。 |
| 镜像与依赖 | [镜像及根文件系统](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/src/boxlite/src/runtime/options.rs#L1206-L1234)、[仓库配置](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/guides/image-registry-configuration.md)、[CodeBox 装包](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/01_getting_started/run_codebox.py#L39-L60) | [OCI 导入](1.1.md#build-an-application-image-from-an-offline-oci-layout)由运维按平台和摘要完成。有限层格式、入口和用户约束。[离线 wheel](1.1.md#install-offline-python-dependencies)按锁安装。没有用户任意拉取仓库标签的路径。 |
| 资源规格 | [CPU、内存、磁盘可配置](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L223-L236)，分数 CPU 有平台和 jailer 限制 | [规格目录](1.1.md#approve-additional-machine-profiles)提供固定整核与内存组合。准入同时检查宿主槽位、CPU 和内存。[资源策略](1.1.md#manage-group-cpu-and-memory)作用于 cgroup。不能热插 CPU、任意扩盘或配置 GPU。 |
| 网络与服务 | [出站策略](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/network_allowlist.py#L50-L89)、[TCP 映射](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/forward_ports.py#L21-L47)、[受控请求凭据](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L28-L34) | 默认无网卡。[显式路由](1.1.md#connect-an-approved-service)只对新建私有 VM 生效。支持指定服务和端口的字节转发。无任意 DNS、通用互联网、宿主凭据注入或公网入口。 |
| 执行会话 | [列举、重新连接运行中的命令](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L394-L410)、[PTY 与尺寸调整](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L578-L599) | [任务](1.1.md#reconnect-to-a-command-or-service)支持一个前台任务和一个服务、输入所有权交接、按游标重连、信号和终端尺寸。历史有界，缺口显式报告。普通 `exec` 保持短连接语义。 |
| 生命周期与数据搬迁 | [选择停机保留和脱离父进程](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/src/boxlite/src/runtime/options.rs#L435-L475)、[克隆与导入导出](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/03_lifecycle/clone_export_import.py#L18-L112) | [保留会话](1.1.md#retain-a-live-private-session)可领回同一个活动 VM，受原授权、空闲期和硬截止限制。跨 Group 使用全新的租约。[归档](1.1.md#back-up-clone-and-roll-back-files)仅搬项目文件。 |
| 快照与检查点 | [托管 checkpoint](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L81-L95)依赖服务端。本地[带内存导出有明确限制](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L383-L392) | 运行时只从租户进入前的基线做实验性清洁重置。业务方可以[复制卷](1.1.md#keep-named-volumes-and-fork-a-cache)或克隆项目。不能导入 `.boxlite`，也不能将内存或进程迁到其他宿主。 |
| SDK 与平台 | [Python、Node.js、Go、Rust、C 与 REST](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L162-L172)，[平台列表](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L237-L252)包含 Apple Silicon 与带 KVM 的 WSL2 | Python 异步与同步、Rust、CLI 和 [Go、Node.js、C](bindings.md)各有覆盖表。发布宿主包为 Linux x86-64 和 AArch64。Apple Silicon HVF 仅开发验证。没有兼容 REST 服务。 |
| 专用 Agent | [Playwright 浏览器](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/05_browser_desktop/automate_with_playwright.py#L29-L58)依赖浏览器环境和可达端点 | [浏览器和桌面](1.1.md#run-chromium-or-a-virtual-desktop)要额外构建工具镜像。验证了离线 Chromium 与 X11 输入、截图。框架适配和原生闭包各有范围。 |

## Python 调用该怎么迁

先决定状态的寿命，再选择下表的原生接口或[兼容适配器](1.1.md#migrate-python-command-callers)。固定原镜像名到批准摘要之前，逐项检查依赖、入口与文件布局。

| BoxLite 用法 | AgentBox 1.1 原生入口 | 需要保留的区别 |
| --- | --- | --- |
| `async with SimpleBox(...)` | 持久项目用 `Group.create/open`，临时计算用 `async with group.lease(...)` | 退出租约会回收 VM。只有确实要丢弃项目时才删除 Group |
| `await box.exec(cmd, *args)`，使用 `SimpleBox` | `await agent.run([cmd, *args])` | [上游结果](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/sdks/python/boxlite/exec.py#L19-L37)是 `exit_code` 和两路文本。[本地结果](../sdk/python/agentbox/transport.py)是 `code` 和两路 bytes。文本解码策略归适配器，二进制文件按原字节传递 |
| 原生 `Box.exec` 返回执行句柄 | `await agent.exec(argv)`，随后读写流并 `wait` 或 `collect` | 显式关闭 stdin。取消等待与取消命令是两件事。不得把重新执行伪装成恢复旧流 |
| `runtime.get(id)` | `Group.open(id)` 加 `group.agent(agent_id)` | 两个 ID 分别代表项目和活动租约。取回 Group 不会自动启动原磁盘，也不会恢复已过期 Agent |
| `box.stop()` 与删除 | `agent.stop()`、`group.wait_reclaimed(batch_id)`、`group.delete()` | 停止使用、确认回收和删除项目可分别发生。适配器需要明确哪个操作由谁触发 |

## 如何判定替代完成

- **工作负载替代。** 同一调用方、同一输入和原隔离要求下，业务输出、失败行为、状态保留、回收和回滚均有对照记录。逐个公布通过的场景。
- **接口兼容。** 只有调用方原代码及其契约测试无需修改便能运行，才可对该版本、语言和方法集合声明直接兼容。当前无此结论。
- **生产切换。** 在已选宿主、负载和信任范围内完成运维验收、独立评审和约定的持续负载验证。现有[短测](qualification.md)不能推导长期故障率或相对性能。

若仅需要离线编程 Agent，可把第一项限定在该业务范围内。若声称全面取代 BoxLite，还需逐项覆盖客户实际依赖的部署方式、接口、平台和状态迁移路径。

# BoxLite 迁移验收用例

## TL;DR

把同一份输入在两侧跑完，核对业务结果、状态归属和回收，再决定能否迁移。1.1 覆盖下表的选定场景。[行为差异](boxlite-gap-analysis.md)决定哪些应用仍需原后端。

## 基线怎么读

[差距分析](boxlite-gap-analysis.md) · [实施任务](boxlite-roadmap.md)

| 证据 | 已核对的内容 | 适用范围 |
| --- | --- | --- |
| [BoxLite 固定样例](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/examples/python/07_advanced/ai_pipeline/host.py) | 历史实测使用 BoxLite 0.17.1 和 Apple Silicon，观察到测试通过、审查批准及流水线成功 | [原始记录](ai-pipeline.md#实际结果)只覆盖该版本和样例 |
| [BoxLite v0.17.4 的 host.py](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/07_advanced/ai_pipeline/host.py) | 2026-12-23 重新核对 SHA-256、应用补丁并比较五个处理函数的语法树。文件与固定样例逐字节相同 | 没有重跑 v0.17.4 原生 AI Pipeline。该版本的编程工作区对照另见 W3 |
| [AgentBox v1.0.0 发布任务](https://github.com/aeilot/AgentBox/actions/runs/51254199644/job/158320567811) | x86-64 KVM 安装版跑通三角色示例。两个独立短测分别完成 45 次单次租用和 48 次快照租用，后者确认 36 次重置和 36 次跨组交接 | 短测租用次数与下方两轮 Pipeline 的计数分开。AArch64 和停机恢复见[1.0 验收记录](qualification-1.0.md) |
| [Pydantic AI](https://github.com/pydantic/pydantic-ai/blob/8b126206ad268d6d5c6a7a5247a8ea6844d33064/tests/harness/boxlite_sandbox/test_boxlite_live.py) 和 [DeerFlow](https://github.com/bytedance/deer-flow/blob/46748a72e9219a0ea181f5932741837a9da3ba2d/backend/packages/harness/deerflow/community/boxlite/provider.py) | 选取公开的真实调用代码和测试，分别固定至 `8b12620`、`46748a7` | 1.1 实测范围分别为指定工作区契约、真实租约管理器与文件调用。没有运行两个框架的完整应用套件 |

在 AgentBox 根目录执行以下命令可以重查 W0 源码。`BOXLITE_SRC` 指向本地 BoxLite 仓库。校验器输出的 `911b12897b92` 是它内置的历史基线。

```sh
set -eu
test "$(git -C "$BOXLITE_SRC" rev-parse HEAD)" = a5002debdb2d0a0ac82a0cb8117b24aef0128225
python3 tools/verify_migration.py --upstream "$BOXLITE_SRC/examples/python/07_advanced/ai_pipeline/host.py"
```

## 1.1 实测范围

| 用例 | 已验证的入口 | 迁移前仍要核对 |
| --- | --- | --- |
| W0 | [双主体、两种池策略](../tests/pipeline.py) | 角色必须各自独占，不能套用共享示例 |
| W1 | [命令、CLI 与 SDK](../tests/context.py) · [上游 Python 示例](../tests/compatibility.py) | `/tmp` 工作目录改到 `/workspace`，用户固定 |
| W2 | [目录往返](../tests/files.py) · [上游原生复制与改名](../tests/compatibility.py) | 目标路径、大小、类型和禁止覆盖。实时挂载仍无对应入口 |
| W3 | [版本提交与恢复](../tests/workspaces.py) · [Pydantic AI](../tests/framework.py) | 显式选择项目或适配器。临时目录和已提交目录分开验证 |
| W4 | [混合规格](../tests/profiles.py) · [OCI](../tests/oci.py) · [离线 pip](../tests/wheels.py) | 镜像和依赖由运维预先批准，拉取和运行分别验收 |
| W5 | [活动会话](../tests/sessions.py) · [DeerFlow](../tests/retention_provider.py) | 用户绑定、空闲计费、冷启动提示和硬截止 |
| W6 | [服务路由与端口](../tests/network.py) | 指定的字节通道可用，任意域名和互联网访问仍无对应入口 |
| W7 | [可重新附着的任务](../tests/jobs.py) | 检查输出缺口、前台与服务各自的时限。普通命令不自动重连 |
| W8 | [项目归档和克隆](../tests/archives.py) · [命名卷和写时复制](../tests/volumes.py) | 仅搬运文件。旧磁盘、快照和进程需在原系统处理 |
| W9 | [本机多语言](../tests/bindings.py) · [受限远程调用](../tests/remote.py) · [浏览器和桌面](../tests/visual.py) | 针对实际客户端选择子集。Linux KVM 为交付目标，HVF 仅用于开发 |

## W0 三个角色各占一台 VM

按[安装版示例](guide.md#run-the-boxlite-ai-pipeline)运行 coder、reviewer、tester。每个调用方一个 Group，批量准入三名 Agent，任一角色缺席时应用不得看到部分成功。

- 业务断言包含测试通过、reviewer 批准和成功终态，失败路径须覆盖审查拒绝、断言失败及嵌套调用中控制面重启。见[消息测试](../tests/messages.py)。
- [两主体回归](../tests/pipeline.py)在单次策略下要求六个不同的已租 VM，另有三台补货。快照策略下要求原三台 VM 共六次确认重置，替换数为零。
- 新增工作区或网络能力后，未申请这些能力的 W0 仍使用原来的独占配置。任何未确认的重置都不能变成下一次可租库存。快照仅在同一信任域试验。

## W1 命令在项目目录内运行

来源为 [SimpleBox 的环境和目录示例](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/01_getting_started/run_simplebox.py#L58-L109)、[逐命令参数](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/sdks/python/boxlite/simplebox.py#L338-L366)及 [Pydantic AI 的命令测试](https://github.com/pydantic/pydantic-ai/blob/8b126206ad268d6d5c6a7a5247a8ea6844d33064/tests/harness/boxlite_sandbox/test_boxlite_live.py#L65-L112)。1.1 支持 argv、二进制流、限时、取消和逐命令 `env`、`cwd`。

| 输入或故障 | 需要观察的结果 |
| --- | --- |
| 同一租约先创建 `/workspace/src`，再以该目录、`COLOR=blue` 运行 Python，argv 含空格和空字符串 | 进程直接看到指定目录、变量和完整参数。第二条不带覆盖的命令仍在 `/workspace`，没有 `COLOR` |
| 分别写入含零字节的 stdout、stderr 后退出 19 | 两路原始字节、退出码和顺序各自正确。普通非零退出不触发命令重试 |
| 目录不存在、不在允许范围、字段超限，或旧宿主无法理解新参数 | 明确报错，没有悄悄改用默认目录或丢弃参数。验证失败时业务命令没有执行 |
| 超时、取消、输出到达限制、客户端断开 | 记录已收到的输出和退出原因，确认无残留业务进程。结果不明时不自动重跑。分开核对调用方要求的截断与错误语义 |

目录范围限定在 `/workspace`。上游目录示例使用 `/tmp`，该子例在受限实现中仍应标记为有差异。用户切换、TTY 和会话恢复另验。

## W2 目录进出与即时挂载

对照 [copy_files.py 的第一个函数](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/copy_files.py#L51-L87)。它把目录复制进原本不存在的 `/app`，再复制到宿主现有输出目录，读取 `app/hello.txt`。

1. 在临时目录准备 `hello.txt`、空文件、空目录、中文文件名和 1 MiB 的二进制文件。记录相对路径、类型、长度、内容摘要及约定的权限位。
2. 1.1 映射到 `/workspace/app`。在 Guest 读回文件、修改一项并新建一项，再导出。验证目标存在与不存在两种目录布局，并检查原宿主输入保持不变。
3. 在传输中停止客户端、用尽空间、重复请求。旧版本或完整新版本二者只能看到一个，临时数据可回收，账本能对上。首版只收普通文件和目录，其他类型显式拒绝。

另用 [mount_host_dir.py](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/mount_host_dir.py#L45-L89)检查实时可见性和只读权限。一次性传输通过后，该项仍保持未支持。

## W3 释放后按引用找回项目

**1.0 原始基线，1.1 默认临时租约保留该行为。** 使用[发布版 wheel 和宿主包](https://github.com/aeilot/AgentBox/releases/tag/v1.0.0)，按[安装指南](../deploy/INSTALL.md)配置凭据。在专用测试服务上运行下列 Python 代码。它创建一个随机命名的临时 Group，结束时只删除该组。保留 Python 断言。

```python
import asyncio
from uuid import uuid4

from agentbox import Client, Group


async def main():
    client = Client.from_env()
    host = await client.info()
    group = await Group.create(
        client=client, name=f"gap-{uuid4().hex}", cpu=1, memory=host["slot_memory_mib"]
    )
    try:
        async with group.lease("writer", image=host["image"]) as writer:
            write = await writer.run(["sh", "-c", "printf kept > kept.txt"])
            assert write.code == 0
            read = await writer.run(["cat", "kept.txt"])
            assert read.code == 0 and read.stdout == b"kept"
            await group.put("control", read.stdout)

        reopened = await Group.open(group.id, client=client)
        assert await reopened.get("control") == b"kept"
        async with reopened.lease("reader", image=host["image"]) as reader:
            check = await reader.run(["sh", "-c", "test ! -e kept.txt"])
            assert check.code == 0
        print("same_lease=kept group_object=kept next_lease_file=absent")
    finally:
        await group.delete(force=True)


asyncio.run(main())
```

2026-12-23 使用从 GitHub 回下载的 v1.0.0 AArch64 包与 wheel，在 Linux 6.18.70-0-virt、QEMU 10.1.5、嵌套 KVM 的临时宿主上采用默认私有策略。观察到以下输出。

```text
same_lease=kept group_object=kept next_lease_file=absent
```

宿主共创建和销毁两台 VM，结束时槽位数和对象字节数均为零，账本状态为 `ok`。以上检查应作为默认临时目录的回归保留。

**1.1 的持久化对照。** [同一段业务代码](../examples/workspace_migration.py)以 BoxLite 0.17.4 和 AgentBox 的工作区适配器各运行一次。先见失败测试，修复文件，在退出 19 时仍保留修改，释放后按引用重开并复测通过。两侧最终文件摘要相同。[版本、平台与命令](1.1.md#reproduce-the-framework-comparison)列出契约测试中的跳过与排除项。

验收时对照 Pydantic AI 的[停止后重开](https://github.com/pydantic/pydantic-ai/blob/8b126206ad268d6d5c6a7a5247a8ea6844d33064/tests/harness/boxlite_sandbox/test_boxlite_live.py#L114-L130)和[释放后按引用重开](https://github.com/pydantic/pydantic-ai/blob/8b126206ad268d6d5c6a7a5247a8ea6844d33064/tests/harness/boxlite_sandbox/test_boxlite_live.py#L132-L146)断言。

- 成功返回写入结果后，调用方无需另调 `group.put`，新进程用原工作区引用启动新 VM，能读回 `kept.txt`。文件未曾写入的另一个 Group 看不到它。
- 在同一工作区内运行一个只依赖 Python 标准库的多文件项目。第一轮暴露失败测试，第二轮写补丁，第三轮换 VM 复测。交付修复前后退出码、补丁和最终文件清单。
- 验证客户端退出、两个写者竞争、持久化中断、宿主重启、删除与重试。不能混合两个版本，已确认的写入不能回退。原始 BoxLite 引用不得被当成 AgentBox 的授权凭证。

## W4 到 W9 的完整业务契约

| 用例 | 上游入口和调用方要求 | 通过条件 |
| --- | --- | --- |
| W4 镜像与规格 | [本地 OCI 包](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/use_local_oci_bundle.py#L48-L99)、[镜像配置](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L223-L240)、[CodeBox](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/01_getting_started/run_codebox.py#L39-L60) | 固定镜像清单和架构，分别启动两种用户空间，核对文件、依赖、用户、环境、入口与实际资源上限。离线预装依赖与在线安装分开记录 |
| W5 同一会话再次领取 | [DeerFlow 创建与释放](https://github.com/bytedance/deer-flow/blob/46748a72e9219a0ea181f5932741837a9da3ba2d/backend/packages/harness/deerflow/community/boxlite/provider.py#L510-L558)、[重新领取](https://github.com/bytedance/deer-flow/blob/46748a72e9219a0ea181f5932741837a9da3ba2d/backend/packages/harness/deerflow/community/boxlite/provider.py#L451-L483)、[文件接口](https://github.com/bytedance/deer-flow/blob/46748a72e9219a0ea181f5932741837a9da3ba2d/backend/packages/harness/deerflow/community/boxlite/box.py#L314-L368) | 同用户同线程在保留期内领回原活动环境，闲置仍计费。不同用户同线程分离。超时、重启和额度回收有明确结果。只恢复目录不能判定活动会话通过 |
| W6 出站与端口 | [域名策略](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/network_allowlist.py#L50-L89)、[端口示例](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/02_features/forward_ports.py#L21-L47) | 用受控本地服务验证默认离线、指定目标可访问、未授权目标不可达、端口关闭及下一租户无旧连接。先分开验证出站和入站，禁止使用真实密钥 |
| W7 交互式任务 | [运行中执行的附着](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/docs/reference/python/README.md#L394-L410)、[交互终端](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/04_interactive/run_interactive_shell.py#L27-L46) | 窗口变化、信号、退出码和断线后按 ID 续接均通过。旧租约不可重新附着。需长驻进程的工作负载另验生存期 |
| W8 状态迁移 | [克隆、导出导入](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/03_lifecycle/clone_export_import.py#L18-L121)、[本地到 REST](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/07_advanced/local_to_rest_migration.py#L103-L158) | 明确迁移文件、磁盘或进程中的哪一层。验证克隆写入互不影响、导入失败不覆盖原项目、可回退。未兼容 `.boxlite` 前只声明文件级迁移 |
| W9 客户端与平台 | [远程执行](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/08_rest_api/run_commands.py#L40-L78)、[浏览器](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/examples/python/05_browser_desktop/automate_with_playwright.py#L29-L58)、[平台](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/README.md#L237-L252) | 每个目标单独验收。远程客户端运行列举和流式命令，浏览器访问受控页面并核对标题，语言或 OS 兼容须运行该端真实应用 |

**W4 的 1.0 原始基线。** 同一次 v1.0.0 KVM 检查中，另建预算为 2 CPU、1536 MiB 的 Group，逐一只变更一个参数。`vcpus=2`、`guest_memory="1GiB"`、`network="enabled"` 和 `image="python:3.12-slim"` 都返回 `IsolationUnavailable`，此时尚未创建任何 VM。调高 Group 配额不能消除这些限制。

1.1 在[宿主规格目录](1.1.md#approve-additional-machine-profiles)中按摘要、整核数、内存及策略精确匹配。扩大 Group 预算仍不能替代登记规格。`network="enabled"` 和任意标签不属于支持的参数。

## 每次迁移要交付的记录

| 字段 | 填写要求 |
| --- | --- |
| 对照 | 用例 ID、原始调用方提交、实际依赖版本、两侧提交和可复现命令 |
| 条件 | 宿主架构、内核、VMM、镜像摘要、配额、池策略、网络与持久化范围 |
| 改造 | 调用方最小 diff、适配器所做转换、明确放弃或改变的语义 |
| 结果 | 逐条断言、退出码、文件摘要、已结算用量、未知区间、残留资源、失败证据和回滚结果 |
| 结论 | 原样通过、经改造通过、受阻、未运行四选一。缺失的对照项单列，不合并成百分比 |

只提交脱敏摘要。不要上传原始账本、凭据、租户文件或 VM 快照。

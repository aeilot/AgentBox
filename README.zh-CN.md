<h1><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/agentbox-dark.svg">
  <img src="docs/brand/agentbox.svg" alt="AgentBox" height="62">
</picture></h1>

[English](README.md) · [安装发布包](deploy/INSTALL.md) · [1.1 版本说明](CHANGELOG.md)

**在 Linux 上执行 Agent，虚机退出后仍可继续同一个项目。**

AgentBox 是单机沙箱运行时。Group 持有配额、项目和缓存，Agent 执行任务，Sandbox 决定隔离边界。宿主上的 Rust 守护进程负责准入、记账与恢复，QEMU/KVM 和 cgroup v2 落实执行限制。

[混合执行示例](examples/mixed_group.py)让 planner 和 coder 共享环境，tester 独占一台 VM。三个 Agent 从同一 Group 取用资源。迁移自 BoxLite 的 [AI Pipeline](docs/ai-pipeline.md) 则为每个角色都分配独占 VM。

![Group 持有项目，三个 Agent 使用两台 VM，独立的全局预热库存由宿主管理。](docs/architecture.zh-CN.svg)

> **生产边界**　默认关闭全局池。需要低启动延迟时，先在受控主机上试用单次租用的 `replace` 模式。`snapshot` 可在同一信任域内验证原 VM 跨组复用。两者尚未通过独立安全评审，请勿向互不信任的生产租户开放。详见[隔离审计](docs/isolation-audit.md)和[安全边界](SECURITY.zh-CN.md)。

## 安装与命令行

按[安装说明](deploy/INSTALL.md)建立本地服务和凭据。1.1 提供 Linux x86-64 与 AArch64 宿主包、Python wheel、Node.js 安装包及 SHA-256 校验和。安装包不含 Guest 镜像。使用包内工具在本地从已锁定的软件包构建。长时验收仍未完成，已通过和未完成的检查见[验证记录](docs/qualification.md)。

```sh
agentbox info
agentbox run -- python3 -c 'print(6 * 7)'
```

`agentbox run` 默认创建临时 Group，等待 VM 回收后删除该组。若希望保存结果，先执行 `agentbox create demo` 并传入 `--group` 对应的 ID。项目名使用 1–96 个 ASCII 字母、数字、下划线、短横线或点。`group.artifacts()` 和 `group.remove(key)` 可列出和删除对象，单组上限为 512 个对象、8 MiB，宿主正文总预算默认为 1 GiB。

## 按需保留状态

| 需要保留什么 | 入口 | 生命周期 |
| --- | --- | --- |
| 已提交的项目文件 | [`group.workspace("editor")`](docs/1.1.md#keep-a-group-project-across-leases) | `await checkout.save()` 发布版本，下一台 VM 按 Group ID 检出 |
| 缓存分支 | [`group.create_volume("cache")`](docs/1.1.md#keep-named-volumes-and-fork-a-cache) | 组内写时复制，未变更的块只计一次 |
| 一台活动 VM | [`group.open_session(thread)`](docs/1.1.md#retain-a-live-private-session) | 停放阶段仍占用原 Group 的配额，有空闲期限和硬截止 |
| 交互命令 | [`agent.start(...)`](docs/1.1.md#reconnect-to-a-command-or-service) | 在有效租约内按执行 ID 和游标重连 |
| 可信成员之间的环境 | [`isolation="shared"`](docs/1.1.md#when-agents-share-one-environment) | 文件系统和 UID 共享，最后一名成员退出才释放 VM |

默认每个 Agent 使用私有离线 MicroVM。宿主可[登记更多规格、OCI 应用、runc 和 gVisor](docs/1.1.md#approve-additional-machine-profiles)。两种容器运行时均在私有 VM 内执行。[服务通道](docs/1.1.md#connect-an-approved-service)、[浏览器与桌面](docs/1.1.md#run-chromium-or-a-virtual-desktop)和[远程网关](docs/1.1.md#run-a-scoped-remote-command)都需显式配置。

## 运行一个 Agent

```python
import asyncio
from agentbox import Client, Group


async def main():
    client = Client.from_env()
    host = await client.info()
    group = await Group.create(client=client, name="demo", cpu=1, memory="768MiB")
    try:
        writer = await group.spawn("writer", image=host["image"])
        result = await writer.run(["python3", "-c", "print(sum(range(10)))"])
        if result.code:
            raise RuntimeError(result.stderr.decode())
        await group.put("answer", result.stdout)
        await writer.stop()
        print(await group.wait_reclaimed(writer.batch_id))
        print((await group.get("answer")).decode().strip())  # 45
    finally:
        await group.delete(force=True)


asyncio.run(main())
```

完整例子见 [Python](examples/hello.py) 和 [Rust](examples/hello.rs)。`delete` 用于清理示例项目。保留项目时记录 `group.id`，后续通过 `Group.open(id)` 恢复访问。

## 构建与验收

需要 Rust 1.90+、Python 3.11+、C 编译器、curl、QEMU 系统模拟器。快照模式还需要 `qemu-img`。构建工具按 [APK 锁文件](guest/packages.lock.json) 校验软件包，生成内核、initramfs 和组合摘要。首次构建需要访问 Alpine 镜像。

```sh
cargo build --locked
cargo build --locked --no-default-features --example hello
python3 tools/build_guest.py
cargo test --locked --all-targets
python3 -m unittest discover -s tests -p 'test_*.py'
```

**Linux 验收**使用本机 KVM、Landlock ABI 6+、seccomp 和 cgroup v2。以下命令适用于具有 `kvm` 组和 systemd 254+ 的专用开发机，测试进程以当前非 root 用户身份运行。每套测试创建临时凭据、账本和独立执行环境。

```sh
sudo systemd-run --wait --collect --pipe --uid="$(id -u)" \
  --property=SupplementaryGroups=kvm \
  --property=Delegate=yes --property=DelegateSubgroup=control \
  --working-directory="$PWD" /usr/bin/python3 deploy/delegated.py run \
  /usr/bin/python3 tests/run.py
```

**Apple Silicon 开发机**可使用 [GuardedHVF 托管模式](docs/apple-hvf.md)运行独占、断网、用完销毁的 VM，也可测试[原生 VZ 与 Apple Containerization](apple/README.md)。普通 `--dev --accel hvf` 仅适用于可信的开发测试。macOS 缺少 Linux cgroup 强制限制和 CPU 计量，服务端不会自动降级。

[部署指南](docs/operations/host.md) 包括守护进程启动、凭据发放、SDK 接入、重启和故障处置。检查已有 cgroup 委托时，可直接运行 `python3 tests/run.py --cgroup-root /path/to/slots`。

## Host-level Global Warm Sandbox Pool

![两组先后领取三台独占 MicroVM。宿主在撤权后选择单次销毁补建或原机快照重置，核实交接再授权。](docs/pool-handoff.zh-CN.svg)

宿主管理员为一台机器选定池策略。客户端可进一步收紧要求。全局库存需要 `--global` 凭据。使用快照时，服务启动和凭据签发都要加上 `--allow-snapshot-reuse`。私有执行保持独立。

| 宿主配置 | SDK 请求 | 租期结束 |
| --- | --- | --- |
| 默认关池 | `reuse="none"` | 一次性私有 VM，销毁后释放容量 |
| `--warm-target 3` | `reuse="fresh"` | 只发放从未租出的 VM。旧实例销毁，后台按目标补货 |
| `--warm-target 3 --allow-snapshot-reuse` | `reuse="global"` | 恢复租前封存的原始基线，验证新身份和代次，达到上限后轮换 |

`warm="required"` 只等待合格库存。`global` 接受宿主选定的策略，`fresh` 拒绝可能复用旧实例的池。重置失败或重启发现未提交的重置时，自动排空全局池。确认已清场并完成排查后，由管理员恢复。维护时用 `pool-drain` 停止新申请并等待现有租约结束。紧急时用 `pool-pause` 撤销全局租约。两者都保留私有执行。操作步骤见[宿主指南](docs/operations/host.md)。

| 阶段 | 承担额度 | 允许的操作 |
| --- | --- | --- |
| 预热、就绪 | 宿主池 | 尚无租户可执行命令 |
| 为 A 绑定、运行、撤权中 | Group A | 整批提交后开放执行，撤权中拒绝新任务 |
| 已确认撤权、重置或销毁 | 宿主池 | 无租户执行权，失败实例隔离销毁 |
| 为 B 绑定、运行 | Group B | 只认可 B 的新租约 |

默认每台预留 768 MiB，三台合计 2304 MiB。每个实例终身使用一个固定 cgroup。换租只转移账本上的归属，宿主始终只预留一次。控制面通过文件描述符传递将执行流交给 shim，守护进程重启期间已授权的流仍可继续。

在一次[单槽 AArch64 KVM 短测](docs/latency.md)中，每种策略运行 20 次。私有冷启动中位数为 945 ms，领取就绪的单次实例为 3.66 ms，补货等待为 999 ms。

## Apple Silicon 同机短测

在一台 Apple M4 上，[原生 Virtualization.framework（VZ）](apple/README.md#faster-cold-boot-on-direct-vz) 启用可选的 Linux Guest 启动优化后，**24 对冷启动全部快于 BoxLite 0.17.4**。与同组基线相比，启动中位数降低 **6.0%**，从启动到销毁的总耗时中位数降低 **30.2%**。另一次 12 对短测中，[GuardedHVF](https://github.com/aeilot/GuardedHVF) 的完整生命周期中位数降低 **42.8%**。两个 Mac 后端均从源码构建，v1.1 发布包仍面向 Linux。

| 运行时 | 冷启动 | 执行 | 回收 | 完整生命周期 |
| --- | ---: | ---: | ---: | ---: |
| AgentBox + GuardedHVF | **106.5 ms** | 21.1 ms | 5.7 ms | **133.9 ms** |
| BoxLite 与 GuardedHVF 同组 | 150.3 ms | 25.1 ms | 62.9 ms | 234.0 ms |
| AgentBox + 原生 VZ，启用启动熵注入 | **134.1 ms** | 20.9 ms | 5.4 ms | **160.4 ms** |
| BoxLite 与 VZ 同组 | 142.7 ms | 24.8 ms | 62.8 ms | 229.7 ms |

服务已启动，镜像在本地缓存。每轮排除一对预跑，再交替测试顺序。每条命令都新建独占、断网的 1 vCPU、512 MiB 虚机，用相同的 CPython 3.12.16 写入并校验 128 KiB 文件，不使用预热池或快照。各列分别取中位数。[VZ 启动分析](docs/evidence/apple-vz-startup/README.md) 记录了原先落后 43.7 ms 的原因和保留的隔离检查。

另一次[原生 VZ 与 GuardedHVF 直接对照](docs/evidence/apple-vz-framework/README.md)中，两者冷启动中位数分别为 **130.77 ms** 和 **101.79 ms**。24 对测试中，托管模式的 GuardedHVF 每次都先就绪。VZ 开发模式使用了更小的专用内核。独立的 6 对追踪显示，VZ 框架启动的 86.87 ms 里，86.28 ms 用于等待回调。

与 Apple 的 [Containerization](https://github.com/apple/containerization) 0.61.0 框架对比，原生 VZ 在 **24 对冷启动中全部更快**：

| 同一 daemon 上的路径 | 冷启动 | 首个正确结果 | 完整生命周期 |
| --- | ---: | ---: | ---: |
| 原生 VZ，精简 Guest 并启用启动熵注入 | **133.4 ms** | **155.6 ms** | **160.8 ms** |
| Containerization worker，通用 Guest | 194.1 ms | 216.1 ms | 221.6 ms |

优势主要来自更小的 Guest。两侧使用同一 Guest 时，原生 VZ 的配对中位数只快 3.0 ms。两条路径底层都是 Virtualization.framework。Apple 的 `container` 命令行[没有测试](docs/evidence/apple-containerization-cold/README.md)。

连续租用 8 次，每次新建虚机时 GuardedHVF 平均耗时 **1,055 ms**，同组 BoxLite 为 **1,889 ms**。另一次对照中，实验性快照回收耗时 **936 ms**，同组 BoxLite 为 **1,908 ms**。每批都交换先后顺序各跑一次，从零库存开始，最后回到零库存。快照回收仅限同一信任域，以上结果仅代表这台机器上的短测。

单次租用池现在会在虚机租出时立即准备下一台，前提是宿主有空余容量。在原生 VZ 上，目标为一台的池连续完成 8 个短租约，耗时从 **1,558 ms** 降到 **1,395 ms**。2 至 8 个租约的 24 对批次全部更快。补货与命令同时运行，命令耗时从 22.0 ms 变为 24.8 ms。命令这么短时，每次新建虚机仍然更快，为 1,279 ms。详见[补货实验](docs/evidence/apple-pool-refill/README.md)。

[VZ 数据与复测](docs/evidence/apple-vz-startup/README.md) · [Containerization 对照](docs/evidence/apple-containerization-cold/README.md) · [GuardedHVF 数据](docs/evidence/apple-guarded/README.md) · [复测步骤](apple/README.md#cold-starts-and-contiguous-short-batches) · [在受控 Mac 上接入 GuardedHVF](docs/apple-hvf.md)

## 从 BoxLite 迁移

**第一项替代验收**覆盖 [BoxLite 上游示例](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/examples/python/07_advanced/ai_pipeline/host.py)。coder、reviewer、tester 各自独占一台 VM。两组各跑一轮，快照模式要求三台原 VM 累计完成六次重置，无补建。单次租用模式则核对六台不同的 VM 和三台待用库存。详见[迁移补丁与验收](docs/ai-pipeline.md)。

[Python 适配器](docs/1.1.md#migrate-python-command-callers)覆盖选定的 Box、SimpleBox 和 CodeBox 操作，需要绑定 Group 和镜像映射。Pydantic AI 与 DeerFlow 分别验证跨虚机恢复项目和续领原环境。依赖实时宿主挂载、任意镜像拉取、公网访问或整机导入的应用仍需改造。GPU 和跨机调度不在 1.1 范围内。

## 设计与运行

| 文档 | 内容 |
| --- | --- |
| [1.1 使用示例](docs/1.1.md) | Python、Rust 和 CLI 的参数、限制和升级 |
| [迁移差距](docs/boxlite-gap-analysis.md) | 按工作负载选择后端和回退路径 |
| [语言绑定](docs/bindings.md) | Go、Node.js 与 C 的调用和验收 |
| [隔离审计](docs/isolation-audit.md) | 已修复问题、测试证据和剩余风险 |
| [长稳测试](docs/endurance.md) | 真实 KVM、跨组交接、资源采样及判定规则 |
| [实施计划](docs/implementation.md) | 已交付范围、下一步和生产准入条件 |
| [运行时语义](docs/runtime.md) | 对象归属、物理层级、额度守恒、调度与恢复 |
| [全局预热池](docs/warm-pool.md) | 匹配策略、快照完整性、身份轮换、失败隔离 |
| [SDK](docs/sdk.md) | 双向命令流、组内存储、重试与错误 |
| [迁移对照](docs/ai-pipeline.md) | 原示例、可应用补丁、消息路由及验收证据 |
| [宿主运维](docs/operations/host.md) | 服务部署、只读审计和故障排查 |

BoxLite 示例的来源和许可见 [第三方说明](third_party/README.md)。

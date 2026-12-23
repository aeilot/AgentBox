# Group SDK 1.0

Python 3.11+ 和 Rust 异步客户端使用同一份 [v1 协议](../src/protocol.rs)。Group 是持久的资源管理对象。Agent 是租约句柄。SDK 不暴露 VMM、实例编号、全局库存或其他 Group 的租约。

## 接入

```sh
python3 -m pip install ./sdk/python
export AGENTBOX_SOCKET=/run/agentbox/api.sock
export AGENTBOX_TOKEN_FILE="$HOME/.config/agentbox/local.key"
```

Python 使用 `Client.from_env()` 或 `Client(socket, token)`。`Group.create` 和 `Group.open` 可显式传入 `client=`，省略则从环境读取。Rust 依赖可指定 `agentbox = { path = "/path/to/AgentBox", default-features = false }`，通过 `Client::from_env()` 或 `Client::new(socket, token)` 构造。示例见 [Python](../examples/hello.py) 和 [Rust](../examples/hello.rs)。

## 独占 MicroVM 批次

下面的异步函数适用于已配置单次租用池的专用主机。A 提交预热意向，B 可直接申请。两次调用独立认证，`run_id` 在每一轮开始时生成，重试时保留原值。

```python
import asyncio
from agentbox import Group


async def run_batch(client, digest, run_id, prewarm=False):
    profile = dict(image=digest, isolation="microvm", sharing="exclusive",
                   reuse="fresh", vcpus=1, guest_memory="512MiB", network="none")
    group = await Group.create(client=client, name=f"trial-{run_id}", cpu=3,
                               memory="2304MiB", request_id=f"{run_id}/create")
    batch = f"{run_id}/batch"
    try:
        if prewarm:
            await group.prewarm(count=3, request_id=f"{run_id}/warm", **profile)
        agents = await group.spawn_many(
            names=("coder", "reviewer", "tester"), lease_s=120, timeout_s=60,
            warm="required", request_id=batch, **profile,
        )
        try:
            results = await asyncio.gather(*(a.run(["id"]) for a in agents))
            if any(result.code for result in results):
                raise RuntimeError("one of the roles failed")
        finally:
            await asyncio.gather(*(a.stop() for a in agents))
        return await group.wait_reclaimed(batch, timeout_s=120)
    finally:
        await group.delete(force=True, request_id=f"{run_id}/delete")
```

`image` 采用预期摘要，`isolation` 只接受 `microvm`，`sharing` 只接受 `exclusive`，`network` 只接受 `none`。默认 1 vCPU 和 512 MiB Guest RAM。Group 的内存预算覆盖宿主预留，不能仅按 Guest RAM 相加。

| 复用和预热组合 | 行为 |
| --- | --- |
| `reuse="none"`，`warm="prefer"` | 默认。只接受从未投入使用的实例，归还后销毁 |
| `reuse="fresh"`，`warm="prefer"` | 使用从未出租的全局实例，允许在容量内创建。只接受 `replace` |
| `reuse="fresh"`，`warm="required"` | 只等单次租用的已验证库存。已获快照许可时仍拒绝快照策略，返回 `IsolationUnavailable` |
| `reuse="global"`，`warm="prefer"` | 允许合格的全局实例，也可创建新实例。要求宿主和凭据有权限 |
| `reuse="global"`，`warm="required"` | 只等候合格就绪实例。不会因超时触发冷启动 |
| `reuse="none"`，`warm="required"` 或提交预热 | 返回 `InvalidInput` |

`client.info()` 的 `pool_strategy` 为 `off`、`replace` 或 `snapshot`。未授权、排空或暂停时只返回 `off`。排空期间已发放的租约仍可执行命令。快照池要求签发凭据时显式指定 `--global --allow-snapshot-reuse`。无此授权时，预热、发租和执行均返回 `PermissionDenied`。`landlock_scoped` 表示配置要求 Linux 信号和抽象套接字隔离域。服务能力只能用于预检，申请时仍须填写隔离要求。要复现原机交接，在已启用快照的专用主机上将示例的 `fresh` 改为 `global`。

Linux 强制模式中，撤销发租凭据会终止它发放的现有租约，包括同主体其他凭据在该租约上打开的流。撤销仅用于后续命令的另一张凭据不会撤销原租约。已授权执行可能因暂停、撤证、超时或故障中断。请以终态回执和应用幂等性处理结果未知。

## API 契约

Rust 的 `key` 对应 Python 的 `request_id`。Rust 通过 `Profile::microvm(digest)` 创建默认配置，设置 `profile.reuse = Reuse::Fresh` 要求单次租用，`Reuse::Global` 接受宿主策略。`Warm::Required` 与 `Warm::Prefer` 决定是否允许现场准备新实例。

| Python 调用 | Rust 调用 | 成功结果 |
| --- | --- | --- |
| `client.info()` / `client.groups()` | `client.info()` / `client.groups()` | 服务能力或本主体的组 |
| `Group.create(...)` / `Group.open(id)` | `client.create(name, cpu, memory_mib, key)` / `client.open(id)` | 持久配置已存在，调用者有权访问 |
| `group.prewarm(count=…, **spec)` | `group.prewarm(profile, count, key)` | 接受一次尽力预热提示，同类请求可以合并，不承诺容量或就绪 |
| `group.spawn(name, **spec)` | `group.spawn(name, profile, lease_s, key)` | 单个 Agent，Rust 便捷接口默认 Prefer |
| `group.spawn_many(names, …)` | `group.spawn_many(names, profile, warm, lease_s, timeout_s, key)` | 整批提交后按申请顺序返回。每个 Agent 有 `id`、`name`、`batch_id` 和 `expires_ms` |
| `group.agent(id)` / `group.agents()` | 同名方法 | 按不可变 ID 恢复句柄，或列出当前已租角色 |
| `agent.exec(argv, timeout_s=…)` | `agent.exec(argv, timeout_s, key)` | 一个已启动的双向 Execution。每台同时限一条命令 |
| `agent.stop()` | `agent.stop(key)` | 撤权已确认，重置或销毁可能仍在进行 |
| `group.wait_reclaimed(batch_id, timeout_s)` | 同名方法 | 当前批次的终态计数。`reset_verified + destroyed` 等于原批大小 |
| `group.put(key, bytes)` / `group.get(key)` | `group.put(name, bytes, key)` / `group.get(name)` | Group 私有二进制对象，不自动挂载至 Guest |
| `async with group.lease(name, …)` | `spawn` 后显式停止并等待回执 | Python 上下文退出时请求停止单个 Agent 并等待最终回执。Group 继续存在 |
| `group.artifacts()` / `group.remove(key)` | `group.artifacts()` / `group.remove(name, request_id)` | 返回按键排序的对象元数据，或原请求提交时是否存在该对象。重试旧删除请求不会影响同名新对象 |
| `group.stats()` / `group.resize(…)` | `group.stats()` / `group.resize(cpu, memory_mib, version, key)` | 本组资源快照或新配置。缩容不能低于已分配量 |
| `group.delete(force=False)` | `group.delete(force, key)` | 默认拒绝有活动租约的组，强制模式仅撤销本组租约。所有旧租约均已完成重置验证或确认销毁后才删除本组持久对象并报告成功 |

`Group.open` 使用 ID。配置版本从 1 开始，Python 默认用当前句柄持有的版本，也可显式传入 `version=`。取消等待、关闭 SDK、Rust `Drop` 都不会自动释放 Group。离开 Python `bind` 上下文则显式停止其持有的整批角色。

## 命令流与限额

Python 的 `agent.run(argv, stdin=b"")` 收集 `Completed(code, stdout, stderr)`。交互式命令可通过 `execution.write(bytes)`、`close_stdin()`、`async for data in execution.stdout` 或 `.stderr`、`wait()` 和 `cancel()` 控制。Rust 支持 `split()` 将读写端交给不同任务，`collect()` 收集未消费的输出。Rust `cancel()` 发送取消请求后仍需 `wait()`。Python `cancel()` 等待终态。停止 Agent 与取消一次命令是两个操作。

| 限制 | 1.0 默认值或范围 |
| --- | --- |
| 名称 | 1–96 个 ASCII 字母、数字、点、下划线或短横线 |
| 单批、租约、命令 | 1–16 个不同角色，租期和命令超时各为 1–3600 秒。批次等待 1–300 秒，且不能超过宿主配置的实例数 |
| 数据传输 | 一行一个 JSON 帧，最大 256 KiB，二进制字段用 Base64。stdin 每块 16 KiB，128 KiB 未消费窗口，stdout 和 stderr 合计 64 MiB |
| 命令和对象 | argv 最多 256 项，序列化上限 64 KiB。单对象 128 KiB，每组最多 512 个、合计 8 MiB，宿主所有组的对象正文默认合计 1 GiB。每个主体最多 256 个未删除 Group |
| 认证和重试 | 每次 RPC 独立连接并认证。写操作需要 1–128 个可打印非空格 ASCII 字符的键，SDK 可自动生成 |

## 重试和错误

服务端用主体、不可变作用域 ID 和请求键查找记录，指纹覆盖操作和参数。创建组以主体为作用域，停止和执行以 Agent 为作用域，其他变更以 Group 为作用域。成功提交的同键请求重放原结果，不更新过期租约。流式 exec 只记录已消费的请求键，**不要对结果未知的命令自动换键重试**。批次的请求键就是 `batch_id`。

Python 捕获 `AgentBoxError` 并检查 `.code`，Rust 使用 `Result<T, Error>` 和 `error.code`。请求被拒绝、命令非零退出、业务断言失败必须分别判断。

| 错误 | 应用处理 |
| --- | --- |
| `IsolationUnavailable` / `PermissionDenied` | 检查镜像、隔离和权限，禁止自动降低要求 |
| `Conflict` / `NotFound` / `StaleLease` | 核对参数、版本、组和活动租约，旧 Agent ID 不会指向新租户 |
| `Busy` / `CapacityExceeded` / `PoolTimeout` | 检查已有命令、组预算或就绪库存。已确认未发租的超时可用新键再次申请 |
| `StorageCapacityExceeded` | 宿主对象总预算不足。先减少对象占用，当预算低于已有用量时仍可等长或缩小覆盖 |
| `StoragePressure` | 新工作被拒绝，停止、删除和读取仍可请求。先处理磁盘水位，再核对原请求状态 |
| `OutcomeUnknown` | 先用原键对账，并查 `group.agents()`。命令流不可回放 |
| `CleanupPending` | 仍在核实释放。按原批次继续等候，尚未确认的额度仍被保留 |
| `OutputLimit` / `InvalidInput` | 缩小输出或修正参数。异常断流不能当作成功 |

`stats()` 的 `config` 含版本、上限、已分配和冻结 CPU。`usage` 含累计 CPU 微秒、`memory.current` 求和、采样峰值、预留和存储字节数。`leases` 区分绑定、使用、排空和重置。`agents` 仅列出本组当前租约。无控制器时 CPU 和实际内存返回 `null`，`complete=false`。缺少任意 CPU 区间时，`cpu_us` 为 `null`，`measured_cpu_us` 只给出能核实的累计值。某个结算区间永久丢失后，该组后续采样也不会将小计当作完整总量。当前内存采样不完整时，`memory_current_bytes` 为 `null`。宿主审计和池总量只对服务管理员开放。

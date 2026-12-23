# 0.1 验证记录

> 这是首版的历史记录。复现该版本请使用 [85160cc](https://github.com/aeilot/AgentBox/tree/85160cc5d278e76f0131ee1afa7a1b3958848636)。当前镜像与验证步骤见 [1.1 验收](qualification.md)和[池策略](warm-pool.md)。[历史隔离记录](isolation-audit.md)保留当时的限制。

## 结论与证据边界

首个验收对象是 [BoxLite 官方 AI Pipeline](ai-pipeline.md)。原版用三个 Box。迁移后每个角色仍独占一台配置 1 vCPU、512 MiB 的 MicroVM。两名测试主体分属不同 Group，先后使用同一组三台 VM。宿主记录六次重置，期间创建三台，没有销毁或补建。仅 A 请求预热。两组领取都要求热实例，不允许临时冷启动。

业务结果由路由器和进程退出码共同判断。实例复用由宿主审计判断。两个成功的应用输出不能证明同一实例发生了安全交接。测试没有覆盖整个 BoxLite API，也没有证明不可信生产租户之间的隔离等价性。

## 复现顺序

先按[首页](../README.md)构建 Daemon、独立 Rust 客户端和本机架构的 Guest。下面的源码校验只下载固定文件，不执行外部示例。

```sh
python3 tools/verify_migration.py
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
cargo test --locked --no-default-features --lib
python3 -m unittest discover -s tests -p 'test_*.py'
```

[校验脚本](../tools/verify_migration.py)检查上游 `911b12897b92ffbc34fd0d07bc355cc743e23652` 的 `host.py`。预期 SHA-256 为 `881ac7513e394a0a075ab9c7f152a90613cbbbea624f6d25b959ac107d5cbbb0`。可通过 `--upstream /path/to/host.py` 指向本地副本。补丁只在临时目录应用。五个带装饰器的业务函数逐一比较语法树，唯一归一化项是 Guest 模块名。

[账本故障测试](../src/bin/agentboxd/tests.rs)对临时数据库设置页数上限，在撤权提交前触发 SQLite 的 `SQLITE_FULL`。重新打开后，原组保留已占的 768 MiB，宿主池没有重复预留，未提交的 CPU 差额也没有入账。后续确认销毁时只结算一次。这个测试不消耗整块磁盘，尚未覆盖 WAL 刷盘失败或宿主突然断电。

### 可选的上游实跑

这一步会执行上游程序、启动 BoxLite VM、下载镜像并在 Guest 安装依赖。需要支持 BoxLite 的开发机、临时空间及外网。单独使用 Python 3.12 环境。请勿向实验环境传递真实秘密。

```sh
python3.12 -m venv .build/reference
.build/reference/bin/python -m pip install boxlite==0.17.1 cloudpickle==3.1.3
.build/reference/bin/python tools/observe_boxlite.py
```

[对照工具](../tools/observe_boxlite.py)检查原始文件及 BoxLite 路由器摘要，用临时 HOME 和 BOXLITE_HOME 运行。通过 `sys.setprofile` 观察原程序没有打印的两次响应和一次发布。它不修改源文件。原版选用可变镜像标签并在 Guest 动态安装 cloudpickle，宿主版本锁定无法保证将来每一次 Guest 下载一致。

### Linux 验收与轮换

在有 KVM、Landlock 和 systemd 委托的专用机上执行。每条命令使用全新临时目录、凭据、服务进程和账本，测试结束时销毁实例。必须启用 Python 断言。

```sh
agentbox_test() {
  sudo systemd-run --wait --collect --pipe --uid="$(id -u)" \
    --property=SupplementaryGroups=kvm \
    --property=Delegate=yes --property=DelegateSubgroup=control \
    --working-directory="$PWD" /usr/bin/python3 deploy/delegated.py run \
    /usr/bin/python3 -u "$@"
}
agentbox_test tests/run.py
agentbox_test tests/service.py
agentbox_test tests/soak.py --rounds 100
```

已有委托目录时可直接执行 `python3 tests/run.py --cgroup-root "$ABX_CGROUP_ROOT"`。`tests/run.py` 依次执行下列前六项。单独运行 `tests/pipeline.py` 即可复查迁移用例。为避免新建 VM 混淆复用结果，轮换试验只在开头预热一次。

| 测试 | 实际核验的判据 |
| --- | --- |
| [clients](../tests/clients.py) | Python、独立构建的 Rust 客户端均能执行命令。关闭池时两台一次性 VM 各销毁一次 |
| [pipeline](../tests/pipeline.py) | 两个主体，三个不同 VMM PID 与三份启动标识。两组使用的集合相同，每次验证挑战和 Guest 身份均更新。每一代撤权先于下一代，最终三台均就绪 |
| [lifecycle](../tests/lifecycle.py) | 主体隔离、组对象持久化、拒绝不支持的规格、核对有效 cgroup 与 seccomp、基线文件脱离、流式二进制输入输出、重启接管、过期句柄、删除完成晚于所有重置回执 |
| [accounting](../tests/accounting.py) | 三个主体共享宿主容量。A 逐台退回两台 VM，B 的命令流保持连接，C 在额度不足时被拒绝，足额后整批接手。按固定叶节点重算每段 CPU 计数，与三组统计、宿主池结算及总量逐项核对 |
| [messages](../tests/messages.py) | 两种 reviewer 拒绝、tester 断言失败、嵌套请求期间控制面崩溃。恢复后 tester 没有重复执行 |
| [faults](../tests/faults.py) | 绑定期间撤销凭据、争抢最后三台、破坏分离后的基线、杀掉 VMM、强制删除、冻结第三个 shim。Linux 还检查 shim 死亡和控制面离线时冻结 shim 的独立到期处理 |
| [service](../tests/service.py) | 需要与部署模板相同的委托布局。同一条命令先经历主动重载，再经历控制面 SIGKILL。核对监督进程自动拉起控制面、Group 对象持久存在、审计仅有一台 VM 和一次命令 |
| [soak](../tests/soak.py) | 两组轮流领取三台，写入工作区、临时文件和内存，检查每轮 machine-id、账本守恒、连续代次与三个原 VMM。这里执行的是标记负载 |

## 本地实测

初版核验时间为 2026-12-22 至 23 日 UTC。下表列出独立运行，不合并为同一环境的对照数据。

| 环境 | 结果 |
| --- | --- |
| Apple Silicon，macOS 27.2.1，Python 3.12.16，BoxLite 0.17.1 | 未修改的上游示例退出码为零。带观察器复跑依次出现 `passed=true`、`approved=true`、`pipeline_complete=success` |
| Linux AArch64，Alpine 3.23，6.18.70-0-virt，QEMU 10.1.5，嵌套 KVM | 非 root 运行，已委托 cgroup v2，`dev=false`、`enforced=true`。六套实机测试、监督进程恢复和 100 轮三台 VM 轮换均通过 |
| GitHub 托管 Ubuntu 24.04，x86_64，QEMU 8.2.2，KVM | [首次公开验收](https://github.com/aeilot/AgentBox/actions/runs/51203953357)核对了 systemd 委托、实际内核限额、两轮 Pipeline 与故障注入，五套集成测试通过 |
| Apple Silicon，QEMU 11.1.3，HVF | 发布构建运行六套集成测试通过。Linux 专项检查不适用 |
| 同一开发机，x86_64 Guest，TCG | 两轮 Pipeline 通过。该结果仅为跨架构功能检查 |

AArch64 Linux 测试宿主是 Apple Virtualization.framework 启动的临时 Linux 虚拟机，4 vCPU、4 GiB RAM、无外网和主机目录挂载。Guest 运行在内层 QEMU/KVM。外层 Linux 直接准备委托，UID 1000 通过 `deploy/delegated.py run` 执行测试，单独验证监督进程的主动重载及崩溃恢复，未以完整 systemd 服务启动。一次运行在第一轮 Pipeline 期间因外层虚拟机报告 `VZErrorDomain Code=1` 中断，未计入通过结果。原镜像重试通过，仍未定位该次中断的原因。

[CI](../.github/workflows/ci.yml) 使用发布构建验收主分支，缺少 KVM 时直接报错。只有拉取请求在没有 KVM 时允许单独检查可信 TCG 示例。主分支在 GitHub 托管临时机上另外执行安装测试，创建独立服务账户并启用仓库内的 systemd 模板。[测试客户端](../tests/installed.py) 通过客户端组权限和凭据接入。执行期间由工作流调用 `systemctl reload`，核对 Daemon PID 改变、命令流仍可双向传输、最终库存为零。[首次安装验收记录](https://github.com/aeilot/AgentBox/actions/runs/51205839815)使用调试构建，通过了重载与停止检查。该安装步骤只适用于一次性 CI 机器。

100 轮最后一次回收后，`inspect` 返回的关键字段如下。`groups_mib` 为零表示没有 Group 继续承担这三台的内存额度，三台仍在池中。每次退出前，测试还检查了关停清理。

```json
{
  "created": 3,
  "destroyed": 0,
  "slots": 3,
  "reset_verified": 300,
  "groups_mib": 0,
  "pool_mib": 2304,
  "reserved_mib": 2304,
  "ledger": "ok",
  "settled_cpu_us": {
    "unknown_intervals": 0
  }
}
```

这次测试使用 Rust 1.98.0 和 Python 3.15.2 构建。两个架构均在同一环境用缓存重建并逐字节比较通过。下列组合摘要用于定位这次试验。压缩库或构建输入改变时应重新审查构建和摘要。

| 架构 | 镜像 ID |
| --- | --- |
| AArch64 | `sha256:22e8d91e5bf8a949694bda944ef799e86975dc4beea19c37cc6f7ee141493000` |
| x86_64 | `sha256:f946154e7f402cc04a989230050c8d1bc26d6ec6e742d89769395610ebf1ba40` |

## 尚未证明

- 嵌套 KVM 和开发机验证不足以给出裸机延迟、密度、吞吐量或对 BoxLite 的性能结论。100 轮成功也不能替代长期稳定性测试。
- 还需执行存储满盘、断电、内核及 VMM 升级、宿主压力与过载、公平性及长时间运行测试。审计保留和恢复演练需在实际部署环境完成。
- 标记消失、快照摘要与挑战回应能发现部分错误。设备状态、跨租户侧信道、宿主共享资源、物理页及秘密残留仍须独立评审。详见[安全边界](../SECURITY.md)及[实施计划](implementation.md)。

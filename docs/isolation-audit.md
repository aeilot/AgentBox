# 0.2 跨 Group 隔离审计

审计日期为 2026-12-23，范围是单机 Linux KVM、固定镜像、独占 MicroVM、无外联与无宿主挂载的执行路径。比较基线为 [85160cc](https://github.com/aeilot/AgentBox/tree/85160cc5d278e76f0131ee1afa7a1b3958848636)。本次为项目内部的设计检查、源码检查、公开依赖公告核对和隔离回归，未取得独立第三方认证。

## 适用结论

| 使用方式 | 当前建议 |
| --- | --- |
| 同一组织、受控调用方、无真实密钥的试点 | 先验证默认私有执行。可在专用主机上小流量试用 `--warm-target 3` 和 `reuse="fresh"`，按下文逐项验收 |
| 同一信任域且需要原机跨组交接 | 使用独立试验主机显式开启快照。保留紧急停池权和回收审计 |
| 相互不信任的外部租户，或持有生产密钥的任意 Guest 代码 | 暂不开放。优先隔离宿主和身份域，完成独立评审、目标机验收和恢复演练 |

实例验收证明的是指定检查通过。文件标记消失、新随机样本或多小时无故障，都不能证明所有内存、内核内部状态、设备缓存和侧信道完全隔离。

## 信任关系和检查方法

把 SDK 参数、Guest 程序、输出、租后文件和旧租约都视为不可信。服务 UID、状态目录、镜像交付、Linux/KVM、QEMU 及依赖、shim、守卫、Daemon 和首次启动的 PID 1 属于可信计算基。项目没有为每个 VM 分配独立宿主 UID。租户不应拥有该 UID、Guest 控制通道、宿主 cgroup 或运维命令权限。

1. 从客户端认证和整批准入沿调用链检查到命令流、撤销、换代、销毁和故障恢复。核对每次写事务前后的实例身份、执行权限、额度承担方及截止时间。
2. 使用隔离测试目录中的真实 QEMU/KVM、不同主体和原始 AI Pipeline 的五个处理函数。按两种策略分别核对 VM 生命周期、Guest 可见状态和结算记录。
3. 在专用测试服务中观察进程中断、策略暂停、授权删除、回收失败、磁盘压力、旧请求重放和部分提交的失败结果。所有失败路径都要求保留未确认的占额。
4. 按[长稳验收方法](endurance.md)持续核对每条 CPU 区间、物理实例归属、身份、标记、资源变化和最终 SQLite 一致性。

## 发现与修复

下表按潜在后果分级。高风险项直接影响跨主体交接或授权，运维项影响可用性和计量质量。复查路径列出相应的实现及测试。

| 风险与原有缺口 | 落地处置 | 复查路径 |
| --- | --- | --- |
| 高 · 从恢复后的工作文件重新计算封存摘要，跨代信任会随可变元数据改变 | 只封存首次验证前的原始快照。基线独立于 VMM 可写目录，逐次新建、校验、挂接并删除工作副本。新代次必须沿用原始摘要 | [VMM](../src/bin/agentboxd/vm.rs)、[事务](../src/bin/agentboxd/store.rs)、[故障](../tests/faults.py)、[双组交接](../tests/pipeline.py) |
| 高 · 宿主与 Guest 的旧消息可能无法区分具体代次和命令 | Guest v2 单次验证，帧双向绑定挑战和执行 ID。检查缓冲区、控制通道和随机样本，拒绝旧上下文 | [Guest](../guest/guest.py)、[shim](../src/bin/agentboxd/shim.rs)、[协议测试](../tests/test_guest.py) |
| 高 · 已建立的执行流可能一直存活到原租约截止 | Linux 守卫固定发租凭据的文件身份，检查授权路径和暂停标志。通过预打开的 `cgroup.kill` 实施撤权。控制面重启不恢复旧租约 | [守卫](../src/bin/agentboxd/guard.rs)、[策略](../tests/policies.py)、[系统服务](../tests/installed_pool.py) |
| 高 · 同主体的低权限凭据能否继承全局执行权 | 发租和执行各自核对全局权限。快照发证需要单独同意，旧授权在升级时保留单次租用范围。`fresh` 拒绝快照策略，未授权或暂停时拒绝新请求 | [请求校验](../src/bin/agentboxd/validate.rs)、[分派](../src/bin/agentboxd/api.rs)、[策略](../tests/policies.py) |
| 高 · VMM 与 shim 共享服务 UID，核验成员和写入范围不足 | 全局模式要求 Landlock ABI 6，shim 和 VMM 各自受限。QEMU 的目录写入限于独立子树。检查 cgroup 恰有对应的两个进程、无子层级且限制未变。每次开机复核镜像及工具摘要 | [Linux 约束](../src/bin/agentboxd/linux.rs)、[叶节点](../src/bin/agentboxd/limits.rs)、[内核观测](../tests/lifecycle.py) |
| 高 · 排队请求可能错过短暂的维护窗口 | 计划排空与紧急暂停使用持久化标志。恢复前检查全局库存为零，持久化新的准入序号。冻结测试服务完成开关后，再恢复调度并核实旧请求被拒绝 | [运维命令](../src/bin/agentboxd/config.rs)、[等待中的请求](../tests/faults.py)、[排空实测](../tests/policies.py) |
| 运维 · 叶节点删除与 CPU 终值落盘之间存在中断窗口 | 先持久化终值，后移除空 cgroup，核实目录清理后才结算释放。未取得数据时记为未知 | [回收](../src/bin/agentboxd/host.rs)、[重开账本测试](../src/bin/agentboxd/tests.rs) |
| 运维 · 补货遇到私有排队、空间不足或服务停机 | 按各组首个可执行请求判断优先级，补货限并发和退避。低水位关闭新工作。退役期间再次检查仍在启动的 shim | [准入](../src/bin/agentboxd/admission.rs)、[水位与关机](../tests/policies.py)、[实际空间压力](../tests/storage.py)、[离线恢复](../tests/recovery.py) |
| 运维 · 同一私有请求在退役期间重复淘汰暖机，部分启动容量被其他组领取后大批次不再补足 | 只对仍缺少的容量决定淘汰数。允许按最新库存补齐可冷启的请求，分开控制私有和全局启动失败退避，只考虑每组首个请求 | [准入](../src/bin/agentboxd/admission.rs)、[混合争用](../tests/contention.py) |
| 运维 · 长时间导出会使读事务持有旧 WAL 视图 | 导出固定尾号，每 128 条释放读取事务，写 stdout 前关闭游标。库存检查只查当前实例、最新配置、最近 1,000 条事件与索引，记录最近隔离异常及计量缺口序号 | [导出](../src/bin/agentboxd/store.rs)、[监控](../src/bin/agentboxd/inspect.rs)、[指标](../src/bin/agentboxd/metrics.rs) |

### 回归中实际出现的失败

- 将验证改成每代仅一次后，原有封存点保留了第一次验证的身份。恢复后的重复验证被正确拒绝，策略测试没有拿到重置回执。封存移到首次挑战之前，重新构建两种架构的 Guest，原机交接通过。
- macOS HVF 测试曾在补货时关闭服务，两个启动中的 shim 晚于销毁请求建立套接字。旧测试实例在空闲截止后退出，已核对进程表。修复后新增启动中关机测试，并在 HVF 和 Linux KVM 复查。开发模式仅验证功能。
- 三台已就绪时只申请一个私有实例，原逻辑实际淘汰了两台。修复后核对了另外两台的原始实例 ID。六组争用三台容量时，两个不同的批次曾在有空位时仍等到 `PoolTimeout`。macOS HVF 和 Linux KVM 均复现了超时。修复后以并发批次验证实际分配的类型、租约及账单。
- Apple Virtualization.framework 外层测试机在一次故障回归和两次混合负载中以 `VZErrorDomain Code 1` 退出。三次均未取得完整结果，排除在通过数据之外。故障回归以相同输入重跑通过。混合负载的两次中断均发生在快照阶段完成后、单次租用阶段期间。需在独立宿主验证，尚不能从外层错误判断具体归因。

## 依赖与镜像

RustSec 复查时使用 `cargo-audit 0.23.0`，公告库固定为 [29d9e4e8](https://github.com/RustSec/advisory-db/tree/29d9e4e844651b31bd6068413007e75158cdb6e4)。原锁文件有 4 条漏洞公告匹配和 1 条不健全实现警告。更新后的 [Cargo.lock](../Cargo.lock) 共检查 97 项，匹配与警告均为零，没有忽略规则。公告命中表示相关版本在公告范围内，不等于已确认运行时触达所有相关代码。

| 依赖 | 调整 | 公告 |
| --- | --- | --- |
| rusqlite 和 libsqlite3-sys | 0.39.0 → 0.44.0，0.37.0 → 0.41.0，内置 SQLite 3.55.0 | [RUSTSEC-2026-0459](https://rustsec.org/advisories/RUSTSEC-2026-0459.html) |
| serde_json | 1.0.154 → 1.0.157 | [0649](https://rustsec.org/advisories/RUSTSEC-2026-0649.html)、[0650](https://rustsec.org/advisories/RUSTSEC-2026-0650.html)、[0659](https://rustsec.org/advisories/RUSTSEC-2026-0659.html) |
| rustix 测试依赖 | 1.1.4 → 1.1.6 | [RUSTSEC-2026-0486](https://rustsec.org/advisories/RUSTSEC-2026-0486.html) |

对照 [Alpine 3.23 main 安全修复库](https://secdb.alpinelinux.org/v3.23/main.json)，记录文件 SHA-256 为 `f566ec6a6e8f207cade118b7823814b50ab26e39ea55cf08d8dc2ef7a3eb228e`。两个架构各 20 个归档、16 个源包，分别使用原生 apk-tools 3.0.14 完成 151 个已发布修复版本的比较。未发现低于这些版本的包。gdbm、libffi、mpdecimal、readline 在本次清单中无对应条目。实验机 QEMU 10.1.5-r0 及其额外依赖按 main 和 [community](https://secdb.alpinelinux.org/v3.23/community.json) 分仓复核。仅覆盖清单已列修复。[Alpine 安全跟踪器](https://security.alpinelinux.org/)可用于跟进其他更新。

```sh
cargo audit --deny warnings
python3 tools/build_guest.py --arch aarch64
python3 tools/build_guest.py --arch x86_64
curl -fsSL https://secdb.alpinelinux.org/v3.23/main.json -o .build/main.json
for arch in aarch64 x86_64; do
  python3 tools/audit_guest.py --database .build/main.json --arch "$arch"
done
```

上面命令使用当前公告库和本机 `apk`。固定基线的摘要和版本适用于本次审计。构建器校验锁文件中的 SHA-256，更新锁文件前另行复核发行方签名、包内数据摘要和归档来源。管理员必须保护受信安装路径，文件哈希检查无法防御特权管理员在检查与打开之间替换文件。

## 生产前仍需验证

- 在实际部署的内核、QEMU、设备和镜像组合上复查 [QEMU 安全支持范围](https://www.qemu.org/docs/master/system/security.html) 和 [Landlock 的覆盖与限制](https://docs.kernel.org/userspace-api/landlock.html)。保留必要的系统更新和双人变更审核。
- 在目标物理机测量内存余量、宿主服务开销、磁盘容量、写放大和断电恢复。按 [cgroup v2 内存归属](https://docs.kernel.org/admin-guide/cgroup-v2.html) 区分物理页与逻辑预留。压力测试没有证明物理介质上的数据已擦除。
- 服务 UID 是共同可信边界。未实现每 VM 独立宿主 UID、全系统调用允许列表或独立硬件证明。继续限制宿主访问、真实凭据和长时间保留的数据。
- 按[运维指南](operations/host.md)演练紧急关闭、升级和回退。新策略仅授予试点主体。出现未知计量、异常跨组身份或未确认清理时阻断新租约，保存私有证据。

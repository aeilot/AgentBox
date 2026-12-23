# 全局池长稳验收

这是手工运行的验收计划。v1 发布仅完成短时回归，长测已暂停。未完成的作业不计通过。详见[发布检查](qualification.md)。

[测试程序](../tests/endurance.py)只接受原生 Linux KVM、已启用的 cgroup v2 委托和全局 Landlock 隔离域。未开启断言、开发模式、HVF、TCG、缺少必需控制器或非预期策略都会失败。测试程序只创建临时服务和专用凭据，模拟中断仅作用于它自己启动的 Daemon。

## 复现

请先根据[宿主部署](operations/host.md)准备系统。在仓库根目录执行。每条命令单独运行也可以。每次运行都从空账本开始，结果不能跨中断拼接。

```sh
cargo build --release --locked
python3 tools/build_guest.py
agentbox_endurance() {
  sudo systemd-run --wait --collect --pipe --uid="$(id -u)" \
    --property=SupplementaryGroups=kvm \
    --property=Delegate=yes --property=DelegateSubgroup=control \
    --working-directory="$PWD" /usr/bin/python3 deploy/delegated.py run \
    /usr/bin/python3 -u tests/endurance.py --daemon "$PWD/target/release/agentboxd" "$@"
}

agentbox_endurance --strategy snapshot --seconds 72000 --period-ms 4750 \
  --max-resets 1000 --handoff-every 500 --min-rounds 11500 --progress-s 300

agentbox_endurance --strategy replace --seconds 72000 --period-ms 7300 \
  --handoff-every 0 --min-rounds 7500 --progress-s 300
```

`--seconds` 指单调时钟的最短测量时长，不含服务启动、首次预热和最后核查。`--period-ms` 限制相邻两轮的最短启动间隔，设为 0 可连续施压。`--min-rounds` 作为最低样本数，达不到即失败。`--handoff-every 0` 用于观察同一守护进程持续运行时的资源变化。

[仓库 CI](../.github/workflows/ci.yml) 在主分支验证两种策略的短测与已安装的系统服务。手动运行同一工作流的默认配置时，两个独立的 x86_64 Linux 作业先分别执行 100 轮混合争用，快照作业另外执行 30 分钟首次恢复专项，之后两个作业各运行 4 小时，取消轮间限速，每 250 轮中断并重启控制面。两组结果按环境和策略分别记录。单独定位混合争用故障时可选择 `policy=snapshot` 或 `policy=replace` 并勾选 `mixed_only`，这类短作业不计作四小时验收。

## 混合争用

[混合测试](../tests/contention.py)使用独立服务，和持续交接测试分别计时。六个 Group 同时申请十份租约，私有批次分别申请 1 和 2 台，严格暖池批次申请 3、2、1、1 台。容量始终为三台，每轮轮换 Group。每批最多等 30 秒，在收齐全部回执后验证旧句柄失效。按审计顺序核对每次绑定的 VM 类型、Group、物理预留上限和 CPU 承担方。结尾检查销毁数量和零预留。单次租用模式还独立检查只需要一台私有实例时保留另外两台原有暖机。

将上方函数中的 `tests/endurance.py` 换成 `tests/contention.py`，分别传入 `--strategy replace --waves 100` 和 `--strategy snapshot --waves 100` 即可复现。结果中的 `wait_ms` 从批次申请开始，到收到全部租约为止，包含排队和必要的冷启动时间。

## 首次恢复与轮换

一台 VM 连续交接上千次时，只测过一次首次恢复。为增加独立基线的样本量，另用 `--max-resets 1`。同一实例先租给 A，恢复后租给 B，归还时必须销毁，再从受信镜像预热。每台 VM 最多贡献一次 `reset_ok`，每两轮更换三台。新基线与同机交接分别计数。最后一轮已重置但尚未出租的 VM 不计为跨组交接。

单独验证首次恢复的稳定性时，选择手动工作流的 `policy=snapshot-rotation`，保持 `mixed_only=false`。这项作业跳过混合负载和半小时专项，直接按 `linux4h-rotation` 连续运行四小时。每台 VM 最多允许一次成功重置。最低 1,200 轮对应 1,800 台独立 VM 的首次恢复和 1,800 次原机跨组交接。通过条件与普通四小时计划分开校验，不得把连续恢复同一个基线的次数作为首次恢复次数。

下表列出可复查的计划。每行单独运行。不将多个分段相加作为持续时长。`--min-rounds` 是最低通过条件，实际轮数由硬件和节奏共同决定。

| 计划 | 策略 | 时长 | 最少轮数 | 最小间隔 ms | 控制面中断间隔（轮） | 每台重置上限 | 检查点间隔 s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `ci45` | x86-64 两种策略各自运行 | 45 秒 | 4 | 0 | 4 | 3 或 0 | 15 |
| `arm45` | AArch64 两种策略各自运行 | 45 秒 | 4 | 0 | 4 | 3 或 0 | 15 |
| `linux30m-snapshot` | 快照 | 30 分钟 | 300 | 0 | 50 | 1 | 60 |
| `arm30m-snapshot` | 快照 | 30 分钟 | 180 | 3900 | 50 | 1 | 60 |
| `linux4h-rotation` | 快照 | 4 小时 | 1200 | 0 | 250 | 1 | 300 |
| `linux4h` | 两种策略各自运行 | 4 小时 | 1200 | 0 | 250 | 250 或 0 | 300 |
| `arm4h-snapshot` | 快照 | 4 小时 | 3000 | 3000 | 250 | 250 | 300 |
| `arm3h-replace` | 单次 | 3 小时 | 1350 | 5500 | 250 | 0 | 300 |
| `arm20h-snapshot` | 快照 | 20 小时 | 11500 | 4750 | 500 | 1000 | 300 |
| `arm20h-replace` | 单次 | 20 小时 | 7500 | 7300 | 0 | 0 | 300 |

`ci45` 和 `linux` 计划用于 x86_64 Linux KVM，`arm` 计划用于 AArch64 Linux KVM。单次租用时 `--max-resets` 的生效值固定为零。45 秒短测与长时计划独立记录。[发布验收](../CONTRIBUTING.md#assemble-a-release)需要按架构选择计划，证据文件必须匹配实际的守护进程与 Guest。

```sh
agentbox_endurance --strategy snapshot --seconds 1800 --max-resets 1 \
  --handoff-every 50 --progress-s 60 --min-rounds 300
```

## 每轮负载

每台测试主机有一个守护进程，6 个独立主体各拥有一个 Group，交替选择不重叠的两批主体。每次预热目标和容量都为 3。两轮整批领取、两轮跨 Group 并行申请，以此循环。每轮独占三台 1 vCPU、512 MiB 的 MicroVM。三台合计占用 2,304 MiB 配置预留。

1. 要求 `warm="required"`，核对就绪库存和全部租约。快照路径必须逐机改变租户，单次租用路径必须从零代开始。上一轮 Agent 句柄再执行返回 `StaleLease`。
2. 每台 Guest 检查 UID/GID、受限端口、网络、环境、空目录、可见启动身份和主机名。分配并写入 4、16、32 或 64 MiB 数据，写工作目录及临时标记，读取 257 字节或 128 KiB 的二进制输入。宿主核对摘要、独立采样、执行身份和预期退出码。每 19 轮包含一次预期非零退出。
3. 从第 3 轮起每 50 轮在满额时发起一次额外申请，要求明确超时。启用控制面中断时，检查原始双向文件描述符在 Daemon 退出期间仍可用，重启后能继续使用，且原命令不可重放。
4. 三份租约并发停止。分别记录到收到全部回执、到三台就绪所花的时间。对照代次上限核实每批重置与销毁数，核对就绪时的内核限制和进程清单。单次租用必须每轮销毁三台，补货的启动时间计入恢复库存的时延。

## 判定规则

[独立账本读取器](../tests/evidence.py) 使用只读 SQLite 连接按 `seq` 增量验证，不让一次全历史扫描拖慢每轮交接。下列任一条件失败都会中止运行，不会自动跳过、补记或重试。

- 审计序号连续，任何时刻最多三份物理预留。准备、就绪、占用、撤权、重置和销毁的前后状态均须一致。正常压力测试禁止出现隔离失败、整批回滚或中断的待准入意向。
- 每个物理实例的下一区间起点必须等于上一区间终点。所有区间差值与每个 Group 的累计值、宿主池值、已销毁及现存 cgroup 的末读数总和相等。未知区间、回退或重复结算均失败。
- `reset_ok` 必须沿用同一 VMM 启动标识、PID 和基线摘要，代次恰好增加 1。租后验证的新身份、挑战和执行随机样本在本次运行内不得重复。仅在同一实例实际交付给下一主体时增加 `same_vm_cross_group_transfers`。最后一次未再次出租的重置不算一次交接。
- [资源采样](../tests/telemetry.py) 在全部实例就绪时采集。检查内存上限、禁用交换、CPU 带宽、进程限制、seccomp、非 root、快照分离和 cgroup OOM 事件。相对首次就绪，Daemon 的文件描述符数增幅上限为 8，三台 shim 或三台 VMM 的合计增幅各为 12。Daemon 和全部 shim 的驻留内存增幅各不得超过 64 MiB。这些是该固定负载的回归预算。VMM 按叶节点限额约束并记录采样，数据库保留量单列。
- 收尾时检查所有组的持久化标记和 CPU 计量，删除六个组，暂停全局池，确认实例、叶节点和预留全部归零。执行 `PRAGMA integrity_check`、外键检查及 `inspect`。必须看到进程成功退出和 `event="verified"` 终态。单条 `checkpoint` 不构成通过证据。

在引入[历史复核](../tools/check_ledger.py)后的运行中，测试结束时另用一个进程只读打开完整账本，逐条重建所有槽位，从 `leased` 事件独立计算实际交接数。要求核对清场、事件总数、计量、交接数和自动排空状态后才能报告成功。该检查在计时结束后进行，不改变单轮耗时的统计口径。早期运行只有上述在线增量核对，无法对已销毁的临时账本追加检查。

## 独立复核输出

将单次进程的标准输出单独保存为 JSON Lines，保留退出状态，标准错误另存。使用 `tee` 时需在 Bash 中开启 `set -o pipefail`。先确认运行环境和进程均成功退出，再复核导出的数据。例如下列命令针对 Linux x86_64 四小时验收。

```sh
python3 tools/check_endurance.py measurements.jsonl --plan linux4h --strategy snapshot \
  --daemon target/release/agentboxd --image-file .build/x86_64/digest
```

[检查工具](../tools/check_endurance.py) 支持上表各计划。需要与实际策略和参数匹配。程序检查首尾记录、检查点顺序和间隔、强制隔离选项、轮换次数、交接数、时间和资源预算及清场条件。可选参数 `--daemon` 和 `--image-file` 对照实际可执行文件和 Guest 摘要文件。CI 同时核对两者。检查通过表示数据与计划一致，来源可信度取决于运行环境。仅凭汇总值无法还原每条 CPU 区间。负向测试使用[实测短样本](../tests/test_endurance_report.py)逐项更改单个字段，确认检查工具能拒绝不一致的数据。

## 如何解读输出

- `latency_ms.batch` 和 `concurrent` 包含从客户端请求到整轮全部分配成功的耗时。`stop_through_receipt` 包含撤权至最终回执，`stop_through_refill` 还包含等候库存恢复。`cycle` 不含有意限速的等待。分位数按向上取整的顺序统计量计算。
- `ready_resources` 分别给出首样、末样和各字段独立的最大样本。Linux RSS 可能重复计入共享页。`slots_memory_kib` 是三个 cgroup 的 `memory.current` 总和。`ledger_kib` 是 SQLite、WAL 和共享内存文件的逻辑大小之和。均不代表每次瞬时峰值。
- 内部审计仅保存环境、摘要和汇总值。不要上传实际账本、凭据、快照、租户标识和完整命令输出。该试验验证持续交接和恢复机制。真实应用吞吐、目标机容量和多租户安全仍需单独定界。

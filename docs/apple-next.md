# AgentBox 下一阶段交接 · Apple Silicon 冷启动与跨组回收

**从任务 1 开始。** 先让两个原生 VZ worker 在同一镜像上交替运行，再判断哪个改动值得与 GuardedHVF 复测。首要目标是让原生 VZ 在相同隔离要求下更早交付可执行的 VM。第二目标是降低连续短任务从空池到清场的总成本。两个结果分开报告。

本文以 [0601b9e](https://github.com/aeilot/AgentBox/tree/0601b9e33fdfc51678c4851b1bdc5016a1a15cc9) 为交接点。下列任务尚未实施，新增命令行选项均为提案。只在本机 Apple Silicon 上做短测，不启动远程节点、Linux 宿主测试、长测或发布流程。GuardedHVF 仓库只作为固定对照。

## 先看清要追回的 29 ms

[原始报告与逐对样本](evidence/apple-vz-framework/README.md)来自同一台 M4。两轮独立运行各测 12 对，交换起始顺序，每个进程另保留一对预跑。服务、Group 和镜像缓存已就绪。每次请求后新建一台独占、断网、无宿主目录共享的 1 vCPU、512 MiB MicroVM，预留 768 MiB。用相同 CPython 3.12.16 以 UID 65534 独占创建并读回 128 KiB，核对解释器和内容摘要。

| 指标，单位 ms | 原生 VZ | 托管 GuardedHVF | 逐对相减再取中位数 |
| --- | ---: | ---: | ---: |
| 冷启动至 `Group.spawn` 返回 | 130.77 | 101.79 | +29.08 |
| 至第一条命令返回正确结果 | 151.81 | 123.39 | +28.64 |
| 启动、执行、销毁回执三段合计 | 157.11 | 129.06 | +28.12 |

- 另测 6 对开启追踪的启动。`FrameworkStart` 平均 86.87 ms，其中 86.28 ms 在同步调用返回后等待回调。Swift 调度和恢复合计约 0.04 ms。若只改框架内部，粗估要省约三分之一。这是量级估算，不能用不同轮次的均值和中位数推算理论极限。
- [服务探针](evidence/apple-vz-framework/markers.json)单独测了 5 次，调用至回调平均 83.39 ms。TCC 请求到回复 7.75 ms，SkyLight 端口到连接 17.92 ms，沙箱编译标记到首条匹配的 XPC 事件 35.01 ms。最后一个区间有明显 CPU 活动，不能把整段认定为编译耗时。首条匹配事件后仅剩约 8.35 ms。
- [Guest 时钟实验](evidence/apple-vz-framework/clocks.json)中，带探针的 Linux 内核约在回调前 0.29 ms 进入 `primary_entry`。缩小内存盘主要影响回调后的时间。上轮裁掉 3.6% 内核体积，12 对只换内核的启动差值中位数为 −0.27 ms，赢 7 对。暂缓重写内核、继续裁驱动、切换队列 QoS 和循环重启同一 VZ 对象，除非有新证据。

## 所有改动共用的约束

1. **冷启动从 SDK 请求开始。** 两侧均使用 `reuse="none"`，每轮前后库存为零，每个 slot 唯一且代次为零。禁止提前启动、恢复模板、后台替换或将回调等同于就绪。保留工作负载、销毁确认、失败记录和异常值。
2. **保持准入顺序。** [shim](../src/bin/agentboxd/vm.rs) 先验 worker，再并行加载 worker 与校验镜像。`admit_apple_guest` 完成全量检查前，worker 不得配置镜像设备或启动 VM。保留[私有内存盘](../src/bin/agentboxd/vm/vz.rs)的描述符绑定、80 字节新鲜记录、独立租约熵、virtio RNG、只读层、Guest 挑战和暂停确认。禁止按路径、mtime 或旧摘要跳过读验。
3. **保持安全配置。** 仅使用公开 VZ 接口。不得绕过 TCC、关闭沙箱、放宽 entitlement 或改动系统服务。原生 VZ 是 `--dev`，托管 GuardedHVF 是 `--hvf-managed`，两者的专用镜像和宿主保障有差异。保持后端显式选择，禁止静默降级。macOS 缺失的 CPU 区间保留为 unknown。
4. **保持资源归属。** Group 拥有持久资源，租约结束先撤权。回收、重置、补货中的 VM 继续占宿主预算。未确认销毁不得释放预留，重置失败必须隔离并销毁。快照交接只用于明确启用的同一信任域。详见[池语义](warm-pool.md)和[托管限制](apple-hvf.md)。

## 任务 1 · 先补齐只换 worker 的对照

**建议第一个提交仅改测试和报告器。** 现有 [apple_cold.py](../tests/apple_cold.py) 可对比 GuardedHVF，也可用 `--control-image` 只换内核。[报告器](../tools/report_apple_cold.py) 的 `check_control` 明确要求两个 worker 相同。不能拿这条路径验证 Swift 改动。

- [ ] 新增互斥的 `--control-worker PATH`，沿用 `--worker` 指定候选。两侧都用原生 VZ、同一个 `--vz-image`、独立服务状态和同一 daemon。保留原有两个模式和历史 JSON 验证逻辑。新模式显式记录比较类型，拒绝歧义。
- [ ] 在 [apple_measure.py](../tests/apple_measure.py) 核对两侧各自的 `doctor`、实际二进制和策略摘要。只允许 worker 哈希及由此派生的策略身份不同。镜像三件套、启动熵模式、资源、负载、权限和机器信息必须相同。记录两份 worker 的源码版本、编译参数与签名权限，不能仅靠 HEAD 推断本地二进制来源。
- [ ] 扩展 [test_apple_cold.py](../tests/test_apple_cold.py)。覆盖同一 worker 冒充候选、同时换内核和 worker、混入不同主机或启用追踪的样本、重复样本、负的嵌套残差、缺失回执及非零库存。保留旧档案离线复算。验证每组首发顺序、胜数、配对差值和按先后手分组的结果。
- [ ] 新模式先跑 2 对冒烟。若两份 worker 完全相同，应在计时前拒绝。用一个只增加诊断标记的独立构建验证可用路径，该冒烟不计入性能结论。

**完成条件**　历史两份 VZ 归档验证通过，负例被拒绝，真实短测能辨别两个 worker，任何身份不明的样本均不能进入汇总。

## 任务 2 · 定位可改变的时间，再提交优化

按下表顺序做。每轮只改一个变量，先写明预期缩短哪个区间和可能把开销移到哪里。每个候选先做 4 对短测。只保留有可重复收益的候选进入最终对照。

| 顺序 | 实施入口与实验 | 决策 |
| --- | --- | --- |
| 2A 框架启动 | 扩展 [vz_service.py](../tests/vz_service.py) 和 [report_vz_service.py](../tools/report_vz_service.py)，在同一次诊断启动中关联 worker 的提交、同步返回、回调、恢复与服务标记。统一时基或只对齐同一对边界。保留每个窗口的原始相对时间 | 若事件丢失、PID 归属不唯一、时钟乱序或区间不闭合，拒收诊断。只输出相对时间和构建身份，禁止提交原始日志、路径、PID、令牌或调用栈 |
| 2B 对照公开配置 | 审阅 [Native.swift](../apple/Native/Native.swift) 和 [Worker.swift](../apple/Sources/AgentBoxApple/Worker.swift)。先核对当前 SDK 中是否存在适用于 Linux 引导、能改变 2A 长区间且保留设备和安全语义的公开选项。若有，记录 API、版本与假设，用任务 1 单变量验证 | 若找不到可控选项，记录 SDK 版本、已排除路径及证据，结束此分支。不得通过私有接口或删除必需设备追求数字 |
| 2C 主机可控开销 | 分解 `ImageVerify` 约 5.63 ms、`FrameworkDisk` 约 4.97 ms 和外层残差约 4.65 ms。先量 [stage_layer](../src/bin/agentboxd/vm.rs) 的复制、绑定、[分块校验](../src/bin/agentboxd/vm/seal.rs) 与控制消息等待。每个校验线程已复用缓冲区。先量四路实际字节数和最慢一路的耗时，只有出现明显偏斜时才试按块长度均衡分配，保持四路上限、偏移与摘要绑定、完整读验和结束时文件身份检查 | 改 Rust daemon 时另做只换 daemon 的同机交替对照，保持 worker 与 Guest 相同，分别记录两侧摘要。现有报告器不允许直接合并不同 daemon 的运行。不得把配置开销移进计时前 |
| 2D Guest 就绪 | 拆分回调后剩余的 `Ready` 区间，检查 [PID 1](../guest/apple-init/src/boot.rs) 的挂载、端口准备与授权等待。仅在确认串行依赖后尝试并行相互独立的准备步骤 | 保留完整就绪协议，检查第一条命令耗时。只换内核用 `--control-image`，改 PID 1 会改变 ramdisk，需独立的 Guest 对照与固定内核，禁止复用只换内核的结论 |

2A 的服务探针仍只跑无业务命令的临时签名 worker。普通 SDK 成绩关闭追踪。2C、2D 的收益单列，不能计入 `FrameworkStart`。若 2B 无可行路径，保留原生 VZ 的真实差距，继续完成 2C 和短批次对照。

**2A 验收**　同一次调用内按时间顺序对齐提交、同步返回、回调和 Swift 恢复，输出原始相对时间及各段差值。按计时精度检查分段加总与外层时间一致。服务事件作为独立时间线叠加展示，不能再加进总时长。扩展 [test_vz_service.py](../tests/test_vz_service.py)，覆盖时基转换、重复或缺失标记、跨调用误配、日志不可读和敏感字段过滤。

## 任务 3 · 验证用户实际等待时间

**冷启动验收。** 候选先与原版直接配对，再与固定 GuardedHVF 比较。每次最终比较各做 AB、BA 两个独立进程，每个进程 12 对，内部轮换顺序，另存一对预跑。每对计算 `候选 − 对照`。为避免选择性汇报，预先采用以下建议判据。

- 两个进程的冷启动差值中位数都小于零，合并至少赢 18/24 对，才称“本机短测冷启动领先”。首个正确结果、完整生命周期分别判定。若执行或回收变慢，列出变化，不能只展示启动数字。
- 安全或清场检查失败即拒收该候选，保留失败记录并定位原因。没有明确胜者就报告实际差距。不能据短测宣称长稳、生产准入、通用上界或 p99。

**短批次与回收。** 复用 [apple_boxlite.py](../tests/apple_boxlite.py) 的连续计时思路，另建 VZ 与 GuardedHVF 的直接对照。每批 2、4、8 个连续租约，两个顺序各一次，批间清场。以空库存到确认最后一个 VM 销毁为一条连续时钟，另记 A 请求停止至 B 首个正确结果的交接时间。保留首次准备、补货、等待与销毁，批内不得插入另一后端。分开列出三种策略。

| 策略 | 账本和验收 |
| --- | --- |
| 双方每次新建 | N 个唯一 slot，N 次确认销毁，0 次重置 |
| 双方单次租用池 | 每次租用不同 VM，分别记录初始补货、命中、缺货等待、未使用替补及其销毁。基于实际预留数核销全部 VM |
| VZ 同信任域快照循环 | 单 slot 首次封存，N−1 次验证重置，最后销毁。与单次租用分表。托管 GuardedHVF 禁止启用同进程恢复 |

最后用 [AI Pipeline](ai-pipeline.md) 检查两位调用方的 coder、reviewer、tester 始终各占一台 VM。替换模式应使用 6 台独立 VM 并补齐 3 台，快照模式保留 3 台并完成 6 次验证重置。运行中库存可占 2304 MiB，服务停止后两种模式均须归零。此项独立于冷启动成绩。

## 在仓库根目录执行

### 第一步 · 离线复核

```sh
git status -sb
git rev-parse HEAD
for d in docs/evidence/apple-vz-startup docs/evidence/apple-vz-framework; do
  (cd "$d" && shasum -a 256 -c SHA256SUMS) || exit 1
  python3.12 -B "$d/verify.py" || exit 1
done
python3.12 -B -m unittest discover -s tests -p 'test_*.py'
```

### 第二步 · 选择已核验的构建

新机器按 [Swift 与 Guest 构建步骤](../apple/README.md#build-and-exercise)、[启动熵配置](../apple/README.md#faster-cold-boot-on-direct-vz) 和 [GuardedHVF 预检](apple-hvf.md#build-and-qualify-locally) 准备。下方路径对应交接时这台 Mac 的本地缓存，Git 不包含这些二进制。**本机默认 `.build/boxlite-bench/native-vz` 和 `.build/apple-vz-seeded` 是旧构建**。只凭文件名无法判断版本。新构建应使用独立目录，重设变量并记录实际摘要。

```sh
daemon="$PWD/.build/boxlite-bench/target/release/agentboxd"
worker="$PWD/.build/vz-start/worker"
guest="$PWD/.build/vz-start/lean-guest"
hvf_guest="$PWD/.build/apple-native"
export GUARDED_HVF="$(realpath ../GuardedHVF/target/release/guarded-hvf)"
codesign --verify --strict "$worker"
shasum -a 256 "$daemon" "$worker" "$GUARDED_HVF"
cat "$guest/digest" "$hvf_guest/digest"
```

将结果与 [cold-ab.json](evidence/apple-vz-framework/cold-ab.json) 的 `environment` 和 [builds.json](evidence/apple-vz-framework/builds.json) 对照。旧基线的 worker 摘要以 `4b95be2f` 开头，VZ Guest 以 `sha256:5957b24d` 开头。前缀只用于辨认，核验使用完整值。重新构建摘要可能变化，按新身份重新准入和复测。

### 第三步 · 现有命令可直接跑的最终对照

仅在有候选或需要复现基线时运行。让 `worker`、`guest`、`daemon` 指向本轮受测版本，按顺序执行。任务 1 的拟议选项不在这些命令中。

```sh
out="$(mktemp -d .build/vz-compare.XXXXXXXX)" || exit 1
agentbox_run_cold_pair() {
  python3.12 -B tests/apple_cold.py --daemon "$daemon" --worker "$worker" \
    --vz-image "$guest" --apple-boot-seed --hvf-image "$hvf_guest" "$@"
}
agentbox_run_cold_pair --rounds 12 --output "$out/ab.json"
agentbox_run_cold_pair --rounds 12 --baseline-first --output "$out/ba.json"
python3.12 -B tools/report_apple_cold.py "$out/ab.json" "$out/ba.json"
agentbox_run_cold_pair --rounds 6 --trace --output "$out/trace.json"
python3.12 -B tests/vz_service.py --daemon "$daemon" --image-dir "$guest" \
  --rounds 5 --output "$out/service.json"
```

服务探针从当前源码另编译临时 worker，不使用 `$worker`。若候选来自另一源码树，需在对应源码树跑探针。镜像差异排查可用[同一 Guest 对照](../apple/README.md#compare-direct-vz-with-guardedhvf)。

### 第四步 · 回归和交付

```sh
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
python3.12 -B tests/vz_boot_seed.py --daemon "$daemon" --image-dir "$guest"
for mode in fresh global tamper; do
  python3.12 -B tests/template_pool.py apple "$mode" --daemon "$daemon" \
    --worker "$worker" --image-dir "$guest" --runtime-layer --apple-boot-seed || exit 1
done
python3.12 -B tests/pipeline.py --dev --accel apple --daemon "$daemon" \
  --worker "$worker" --image-dir "$guest" --runtime-layer --apple-boot-seed
python3.12 -B tests/apple_managed.py --daemon "$daemon" --image-dir "$hvf_guest" --runtime-layer
```

- [ ] 为变更补负例。没有启动记录、记录截断、标签错误、缺 RNG、镜像等长篡改、恢复失败均不得发布。缺失记录时应在进入 `FrameworkStart` 前失败。若改共享 Swift 代码，另验 Containerization 的未注入熵镜像及不兼容 worker 的拒绝路径。
- [ ] 将新结果放入 `docs/evidence/apple-vz-<实验名>/`。交付原始相对时间、预跑、失败汇总、源码和制品身份、复测命令、离线验证脚本及 `SHA256SUMS`。禁止覆盖历史报告。没有设备或权限时只交付可验证部分，逐项标记未测。
- [ ] 报告每个实验的假设、唯一变量、实测差值、是否保留和回退方式。无收益时移除实验性运行时分支，保留可复用测量工具。回退时先停止准入并排空库存，再恢复上一套已核验 daemon、worker、Guest 和策略，复核后再准入。
- [ ] 冷启动与批次均给出结论后，再按[实施计划](implementation.md)和[BoxLite 迁移差距](boxlite-gap-analysis.md)排期。独立安全评审、长时运行和生产资格仍需单独安排。

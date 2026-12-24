# 安全边界

AgentBox 1.1 的[内部验证](docs/isolation-audit.md)记录了新增的信任边界与早期隔离审计的范围。请在专用测试机与可销毁的测试数据上验证。**不要把同一宿主开放给相互不信任的生产租户。** 代码尚未通过独立安全评审，长测暂停，未形成 1.1 的长时稳定性结论。新建一次性 VM 可避免租期之间共享 VMM 进程。快照模式的同机复用仅限一个受控信任域。

## Apple Silicon 源码构建

[GuardedHVF 托管模式](docs/apple-hvf.md)要求专用非 root 账户、独立核准的摘要和实际的宿主隔离探测。每台虚机仅供一个租期独占，断网运行，用完销毁，预热库存也遵循这一约束。[宿主隔离策略](https://github.com/aeilot/GuardedHVF/blob/main/SECURITY.md)使用 macOS 私有 Seatbelt 接口，升级系统或依赖后需要重新验收。原生 VZ、Containerization 和 Mac 快照回收都需要开发模式。

Mac 始终报告 `enforced=false`，缺少 Linux cgroup 计量和独立看门狗。无法测量的 CPU 区间记为未知。要求 Linux KVM 强制隔离的客户端仍会拒绝 Mac 节点。以下部署边界适用于 Linux 1.1 版本。

## 信任关系

| 边界 | 保护措施 | 仍需信任的部分 |
| --- | --- | --- |
| 本地调用者 → Daemon | 受限 Unix socket、随机 bearer token、按主体授权的不可变 Group 及 Agent ID、操作授权和帧上限 | 服务账户、安装目录、认证文件和 socket 所在目录由运维独占。登录服务账户本身等于管理员权限 |
| 工作负载 → Guest | 每台 VM 独立内核，租户命令以 UID/GID 65534 运行，清空辅助组，设置 `no_new_privs` 和进程、FD、文件大小限制，工作目录与临时目录用 tmpfs | 受控启动镜像中的 PID 1。Guest 给出的退出码、输出和测试结果只能作为业务数据 |
| Guest → Host | 固定设备配置，无网卡、共享目录、租户设备或持久磁盘。Linux 使用非 root、Landlock、QEMU seccomp 和额外过滤，独立 cgroup v2 限额 | 宿主内核、KVM、QEMU、动态库、设备实现、shim 和 Daemon。未提供每个 VMM 独立宿主 UID、PID 命名空间或完整系统调用允许列表 |
| 租期 A → 租期 B | 私有与全局单次租用均销毁。快照路径使用独立截止、暂停、封存原始基线、逐次校验副本、恢复及新挑战、换代 | 依赖 VMM 完整恢复内存和设备的能力。测试标记消失和新随机样本无法证明所有可观测状态都已擦除 |

硬件侧信道、内核或 VMM 漏洞、物理攻击、存储介质取证、宿主管理员失陷和对宿主服务的完整可用性保证不在当前覆盖范围内。单 UID 运行所有控制与执行进程意味着必须保护该账户。文件限制只覆盖 [Landlock 支持的访问类型](https://docs.kernel.org/userspace-api/landlock.html)。请核对 [QEMU 的安全模型](https://www.qemu.org/docs/master/system/security.html)，尤其是加速器、机器类型及设备的支持边界。

## 默认与显式选择

- 共享执行仅供同组、同凭据、彼此信任的成员协作，最多八名成员。共享 UID、文件和硬截止。单独的命令流与 ID 不能隔离成员。需要独立边界时各用一台私有 VM。
- 活动会话停放时保留原 VM，原 Group 持续占额，不能交给其他 Group。提前回收、到期或更换凭据可能导致无法继续使用原环境。
- runc 和 gVisor 需要专用的私有离线 VM。审核批准的镜像、运行时与依赖。将 OCI 应用、浏览器内容、离线 wheel 作为业务输入，构建目录与服务状态分开。限制调试端口的访问者。

- 默认使用原生 Linux KVM、独占离线 VM 和固定镜像摘要。全局池默认关闭。缺少控制器、Landlock ABI 3、有效凭据或合格后端时拒绝。全局配置另需 [Landlock ABI 6](https://docs.kernel.org/userspace-api/landlock.html) 的信号与抽象套接字隔离域。`--dev` 仅用于可信负载的调试。`hvf` 和 `tcg` 需要显式开发模式。
- 全局单次租用需正数 `--warm-target`、发证参数 `--global` 和 SDK 参数 `reuse="fresh"` 或 `"global"`。快照策略须在 `serve` 和 `provision --global` 两处都加 `--allow-snapshot-reuse`，且 SDK 选择 `reuse="global"`。只有 `--global` 或旧版未记录快照许可的凭据不能访问快照池。两种池都禁止同时把一台 VM 出租给多个 Agent。
- 默认没有网络。只有新建的私有 VM 可以使用显式批准的[命名网络](docs/1.1.md#connect-an-approved-service)。映射的 Unix 服务必须能够独立处理不可信的 Guest 数据。禁止映射管理接口、开放代理或带管理员权限的服务。共享机器上使用带凭据的 `open_port`。本机 TCP 端口发布会让其他本地进程也能连接。
- 可选[远程执行网关](docs/1.1.md#run-a-scoped-remote-command)只用于受控私网。每张获准的客户端证书使用独立的本机主体，限定 Group 范围和网络入口。远程请求可以在新建的独占 VM 中执行任意命令。不要分发本机 daemon 凭据。
- 不注入宿主环境变量、令牌、SSH agent、挂载或真实密钥。不得将本地 socket 暴露到网络。避免将秘密放入名称、请求 ID、日志或命令行。应用日志可能含 Guest 输出。
- 对象、已提交工作区、卷数据块、审计和请求结果保存在私有 SQLite 文件中。项目归档和离线备份也要按租户数据保护。静态数据未加密。逻辑删除无法保证副本、WAL、备份和物理介质中的数据已被擦除。应限制磁盘使用、访问和保留时间。
- 撤销凭据会拒绝新请求。Linux 强制模式还会终止由该凭据发放的活跃租约。其他同主体凭据只能按自身权限发起后续命令。紧急情况下按[处置指南](docs/operations/host.md)执行 `pool-pause`，它覆盖全部全局租约，保留私有任务。

## 发现安全问题

请通过仓库维护者的私密渠道联系。若仓库启用了 GitHub 私密漏洞报告，可从 Security 页面提交。提供脱敏版本、镜像摘要、隔离模式、受影响的生命周期阶段与最小复现。不要公开真实租户数据、凭据、状态库、完整快照或未修复问题的敏感细节。

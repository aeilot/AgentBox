# Native clients

Use the language your application already runs. Each client sends API v1 requests over the local Unix socket. They share the same Group IDs, pool permissions, quotas, command limits and audit trail. A Go, Node or C application needs no Python interpreter to talk to the daemon.

| Capability | Go | Node.js ESM | C11 |
| --- | --- | --- | --- |
| Connect with the application credential | `agentbox.FromEnv()` | `Client.fromEnv()` | `abx_client_from_env` |
| Create or reopen a Group | `Create`, `Open` | `create`, `open` | `abx_group_create`, `abx_group_open` |
| Inspect a Group, conditional resize, delete | `Stats`, `Resize`, `Delete` | `stats`, `resize`, `delete` | `abx_group_stats`, `abx_group_resize`, `abx_group_delete` |
| Start one exclusive microVM | `Spawn` | `spawn` | `abx_group_spawn` with the private default profile |
| List live Agents or recover one | `Agents` | `agents` | `abx_group_agent` by ID |
| Atomic batch, named network or explicit reuse | `SpawnMany` | `spawnMany` | Use another client to launch the batch |
| Execute a command with binary input, cwd and env | `Run` | `run` | `abx_agent_run` |
| Revoke a lease, wait for its entire batch | `Stop`, `WaitReclaimed` | `stop`, `waitReclaimed` | `abx_agent_stop`, `abx_group_wait_reclaimed` |

Use [Python or Rust](1.1.md) for interactive I/O, retained sessions, projects and file trees. These three bindings expose a buffered one-shot command interface. They pump the input and output concurrently and retain at most 64 MiB of combined output. Nonzero exit is a normal result. The default guest has 512 MiB RAM, one vCPU, no network and no reuse. The stock host charges 768 MiB for that reservation.

## Prepare a client

Obtain `AGENTBOX_SOCKET`, `AGENTBOX_TOKEN_FILE` and `AGENTBOX_IMAGE_DIGEST` from the operator using the [installation guide](../deploy/INSTALL.md). Never include the token in your source or command arguments.

**Go 1.23 or newer.** The module is rooted at the repository tag. Run `go get github.com/aeilot/AgentBox/sdk/go@v1.1.0` in your application. The package name is `agentbox`. The [example](../examples/go/main.go) builds without third-party dependencies.

```go
group, err := client.Create(ctx, "pipeline", 3, 2304, createID)
if err != nil { return err }
roles, err := group.SpawnMany(ctx, []string{"coder", "reviewer", "tester"},
    agentbox.SpawnOptions{Image: digest, RequestID: batchID})
if err != nil { return err }
for _, role := range roles {
    if err := role.Stop(ctx, ""); err != nil { return err }
}
_, err = group.WaitReclaimed(ctx, batchID, 120)
return err
```

The snippet retains the Group for the next batch. A controller that fails halfway through the loop can list the remaining Agents and stop them. Use `errors.As` to inspect `*agentbox.Error`. For a cancelled context check the outcome code even if `errors.Is(err, context.Canceled)` is true. Use a fresh context to reconcile.

**Node.js 20 or newer.** Download the [tarball](https://github.com/aeilot/AgentBox/releases/download/v1.1.0/agentbox-runtime-1.1.0.tgz), verify its checksum and run `npm install --ignore-scripts ./agentbox-runtime-1.1.0.tgz`. Use the [package guide](../sdk/node/README.md) and [TypeScript declarations](../sdk/node/index.d.ts). The module uses only Node built-ins. An AbortSignal disconnects the call. Read `error.code` on `AgentBoxError`.

**C11.** Build the client library from the tagged source, using the same target ABI as the application. With a Linux GNU toolchain use the following commands at the repository root.

```sh
cargo rustc --release --locked --no-default-features --features c-api --lib --crate-type staticlib
cc -std=c11 -Wall -Wextra -Werror -Isdk/c examples/echo.c target/release/libagentbox.a \
  -ldl -lpthread -lm -o target/agentbox-c
```

Read the [header](../sdk/c/agentbox.h) for lifetimes. Handles own their client state and are restricted to the creating thread. Initialize output pointers to NULL and pass valid input buffers until the call returns. Read the returned buffers before freeing `abx_output`. Check the first byte of `status.code` for every operation. The [example](../examples/echo.c) releases its first handle before reopening the same Agent.

## Lifecycle and retry rules

Persist a new request ID for each mutation that must survive a lost reply. IDs are 1–128 printable non-space ASCII bytes. Empty Go IDs, omitted JS IDs and NULL C IDs generate new ones. A spawn ID identifies its entire batch. A resize requires a matching configuration version. Opening the Group or reading statistics supplies the current version. A cached handle keeps its initial configuration.

An `OutcomeUnknown` can follow a committed change. Reopen the Group and list leases before deciding whether to retry. A command that lost its reply can already have written files or contacted a service. Do not automatically submit it under a new key. Stopping an Agent, checking a batch receipt and deleting a Group are separate actions. Releasing a local handle does none of them.

## Run the external programs

Build all three examples on a dedicated Linux KVM host with the [test prerequisites](../CONTRIBUTING.md#exercise-real-vms) installed. The Node example uses the source module. CI also runs it against the installed tarball.

```sh
cargo build --locked --bin agentboxd
cargo rustc --locked --no-default-features --features c-api --lib --crate-type staticlib
mkdir -p target/debug/examples
go build -o target/debug/examples/agentbox-go ./examples/go
cc -std=c11 -Wall -Wextra -Werror -Isdk/c examples/echo.c target/debug/libagentbox.a \
  -ldl -lpthread -lm -o target/debug/examples/agentbox-c
sudo systemd-run --wait --collect --pipe --uid="$(id -u)" \
  --property=SupplementaryGroups=kvm \
  --property=Delegate=yes --property=DelegateSubgroup=control \
  --working-directory="$PWD" /usr/bin/python3 deploy/delegated.py run \
  /usr/bin/python3 -u tests/bindings.py --node "$(command -v node)"
```

[The harness](../tests/bindings.py) uses three unrelated identities with no pool permissions. Each binary receives 256 KiB through stdin, runs a guest command, returns the exact binary stream and writes `diagnostic` to stderr. The deliberate command exit status is 17. The harness independently verifies an empty Group list and complete teardown and replays the ledger before moving to the next language.

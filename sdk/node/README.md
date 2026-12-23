# AgentBox for Node.js

This ESM client talks directly to a local AgentBox daemon over a Unix socket. It includes TypeScript declarations. Use Node.js 20 or newer and the tarball from the [AgentBox release](https://github.com/aeilot/AgentBox/releases/tag/v1.1.0).

```sh
npm install --ignore-scripts ./agentbox-runtime-1.1.0.tgz
```

Set `AGENTBOX_SOCKET`, `AGENTBOX_TOKEN_FILE` and `AGENTBOX_IMAGE_DIGEST` using the operator's configuration. Keep the credential file private. The example runs an offline command on a private VM.

```js
import { Client } from "agentbox-runtime";

const client = Client.fromEnv();
const group = await client.create({ name: "demo", cpu: 1, memoryMiB: 768 });
try {
  const agent = await group.spawn("runner", { image: process.env.AGENTBOX_IMAGE_DIGEST });
  try {
    const result = await agent.run(["cat"], { stdin: Buffer.from("Hello\n") });
    process.stdout.write(result.stdout);
    process.exitCode = result.code;
  } finally {
    await agent.stop();
    await group.waitReclaimed(agent.batchId);
  }
} finally {
  await group.delete({ force: true });
}
```

This example deletes its own disposable Group. In a persistent project, record `group.id` and call `client.open(id)` from the next process. Use `group.stats()` for a current configuration and submit its version when resizing. `group.config` is the snapshot from create or open.

Each request accepts an optional `signal` and `requestId`. Aborting a request disconnects the caller. A lost reply may mean the operation already ran. On `AgentBoxError` with code `OutcomeUnknown` inspect the Group before retrying. No commands are replayed automatically. The client captures up to 64 MiB of combined binary output. A nonzero command exit is a result.

See [the client contracts](https://github.com/aeilot/AgentBox/blob/v1.1.0/docs/bindings.md) for the supported surface and reconciliation rules.

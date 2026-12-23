// Send bytes to stdin. The guest deliberately returns 17.
import { Client } from "../sdk/node/index.js";

const chunks = [];
let length = 0;
for await (const chunk of process.stdin) {
  length += chunk.length;
  if (length > 1024 * 1024) throw new RangeError("Input exceeds 1 MiB");
  chunks.push(chunk);
}

const client = Client.fromEnv();
const project = await client.create({ name: "node-demo", cpu: 1, memoryMiB: 768 });
let deleted = false;
try {
  const group = await client.open(project.id);
  await group.resize({ cpu: 2, memoryMiB: 1536 });
  const agent = await group.spawn("echo", { image: process.env.AGENTBOX_IMAGE_DIGEST });
  const stats = await group.stats();
  if (stats.leases.leased !== 1 || !stats.usage.reserved_bytes)
    throw new Error("Missing reservation");
  const output = await agent.run(["sh", "-c", 'cat; echo "$WORD" >&2; exit 17'], {
    stdin: Buffer.concat(chunks),
    cwd: "/workspace",
    env: { WORD: "diagnostic" },
  });
  await agent.stop();
  const receipt = await group.waitReclaimed(agent.batchId);
  if (receipt.destroyed !== 1) throw new Error("Expected one private teardown");
  await group.delete();
  deleted = true;
  process.stdout.write(output.stdout);
  process.stderr.write(output.stderr);
  process.exitCode = output.code;
} finally {
  if (!deleted) await project.delete({ force: true });
}

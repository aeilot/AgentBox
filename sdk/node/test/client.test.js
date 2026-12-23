import assert from "node:assert/strict";
import { test } from "node:test";
import { inspect } from "node:util";
import { Client } from "../index.js";
import { frames, collect } from "../transport.js";

const unknown = { code: "OutcomeUnknown" };

test("multibyte frames and output following an acknowledgement", async () => {
  const buffer = Buffer.from(
    [
      JSON.stringify({ ok: { execution: "任务" } }),
      JSON.stringify({ event: "stdout", data: "AP8=" }),
      JSON.stringify({ event: "stderr", data: "YQ==" }),
      JSON.stringify({ event: "exit", code: 17 }),
      "",
    ].join("\n"),
  );
  for (let i = 1; i < buffer.length; i++) {
    const reader = frames([buffer.subarray(0, i), buffer.subarray(i)]);
    const ack = (await reader.next()).value.ok;
    assert.deepEqual(await collect(reader, ack.execution), {
      execution: "任务",
      stdout: Buffer.from([0, 255]),
      stderr: Buffer.from("a"),
      code: 17,
    });
  }
});

test("reject bad events, malformed bytes, incomplete and oversized frames", async () => {
  for (const text of [
    "\xff\n",
    '{"event":"stdout","data":"--"}\n',
    '{"event":"exit"}\n',
    '{"event":"exit","code":1}',
    '{"event":"failed"}\n',
    " ".repeat(256 * 1024) + "{}\n",
  ]) {
    await assert.rejects(collect(frames([Buffer.from(text, "latin1")]), "id"), unknown);
  }
  const failure = { event: "failed", error: { code: "StaleLease", message: "closed" } };
  await assert.rejects(collect(frames([Buffer.from(JSON.stringify(failure) + "\n")]), "id"), {
    code: "StaleLease",
  });
});

test("preflight cancellation and redacted credentials", async () => {
  const client = new Client("/unused", "do-not-print");
  assert.ok(!inspect(client).includes("do-not-print"));
  await assert.rejects(client.groups({ signal: AbortSignal.abort() }), { code: "Unavailable" });
});

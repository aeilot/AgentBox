import { once } from "node:events";
import { createConnection } from "node:net";

const frameLimit = 256 * 1024;
const chunkLimit = 16 * 1024;
const outputLimit = 64 * 1024 * 1024;
const decoder = new TextDecoder("utf-8", { fatal: true });

export class AgentBoxError extends Error {
  constructor(code, message, options) {
    super(message, options);
    this.name = "AgentBoxError";
    this.code = code;
  }
}

export function invalid(message) {
  throw new AgentBoxError("InvalidInput", message);
}

export function unknown(cause) {
  throw new AgentBoxError("OutcomeUnknown", "Response unavailable, reconcile before retrying", {
    cause,
  });
}

function failure(value) {
  if (!value || typeof value.code !== "string" || !value.code || typeof value.message !== "string")
    unknown();
  throw new AgentBoxError(value.code, value.message);
}

function encode(value) {
  const data = Buffer.from(JSON.stringify(value) + "\n");
  if (data.length > frameLimit + 1) invalid("Frame too large");
  return data;
}

// A single iterator owns the entire connection. The execution acknowledgement
// and the first output events may arrive in the same socket read.
export async function* frames(input) {
  const frame = Buffer.allocUnsafe(frameLimit);
  let used = 0;
  for await (const chunk of input) {
    let offset = 0;
    while (offset < chunk.length) {
      let end = chunk.indexOf(10, offset);
      const complete = end !== -1;
      if (!complete) end = chunk.length;
      if (used + end - offset > frameLimit) unknown();
      used += chunk.copy(frame, used, offset, end);
      offset = end + 1;
      if (!complete) break;
      let message;
      try {
        message = JSON.parse(decoder.decode(frame.subarray(0, used)));
      } catch {
        unknown();
      }
      if (!message || typeof message !== "object" || Array.isArray(message)) unknown();
      used = 0;
      yield message;
    }
  }
  if (used) unknown();
}

async function receive(reader) {
  const { value, done } = await reader.next();
  if (done) unknown();
  return value;
}

function send(socket, data) {
  return new Promise((resolve, reject) => {
    socket.write(data, (err) => (err ? reject(err) : resolve()));
  });
}

async function writeInput(socket, data) {
  for (let i = 0; i < data.length; i += chunkLimit) {
    await send(socket, encode({ op: "stdin", data: data.toString("base64", i, i + chunkLimit) }));
  }
  await send(socket, encode({ op: "eof" }));
}

// Coalesce tiny writes. Retaining one Buffer per frame would make memory
// depend on the number of events as well as on the documented byte limit.
class Capture {
  #blocks = [];
  #used = 0;
  append(data) {
    const last = this.#blocks.at(-1);
    const blockSize = 64 * 1024;
    if (!last || this.#used + data.length > blockSize) {
      if (last) this.#blocks[this.#blocks.length - 1] = last.subarray(0, this.#used);
      this.#blocks.push(Buffer.allocUnsafe(blockSize));
      this.#used = 0;
    }
    this.#used += data.copy(this.#blocks.at(-1), this.#used);
  }
  bytes() {
    const tail = this.#blocks.pop();
    if (tail) this.#blocks.push(tail.subarray(0, this.#used));
    return Buffer.concat(this.#blocks);
  }
}

export async function collect(reader, execution) {
  if (typeof execution !== "string" || !execution) unknown();
  const stdout = new Capture(),
    stderr = new Capture();
  let total = 0;
  for (;;) {
    const msg = await receive(reader);
    if (msg.event === "failed") failure(msg.error);
    if (msg.event === "exit") {
      if (!Number.isInteger(msg.code) || (msg.code | 0) !== msg.code) unknown();
      return {
        execution,
        code: msg.code,
        stdout: stdout.bytes(),
        stderr: stderr.bytes(),
      };
    }
    if ((msg.event !== "stdout" && msg.event !== "stderr") || typeof msg.data !== "string")
      unknown();
    const data = Buffer.from(msg.data, "base64");
    if (!data.length || data.toString("base64") !== msg.data) unknown();
    total += data.length;
    if (data.length > chunkLimit || total > outputLimit)
      throw new AgentBoxError("OutputLimit", "Command output too large");
    (msg.event === "stdout" ? stdout : stderr).append(data);
  }
}

// A transport interruption never replays a request, including an exec.
export async function request(path, token, command, id, signal, stdin) {
  const data = encode({ v: 1, token, id, command });
  const seconds = command.timeout_s ?? 0;
  if (!Number.isInteger(seconds) || seconds < 0 || seconds > 3600) invalid("Invalid timeout");
  if (signal?.aborted)
    throw new AgentBoxError("Unavailable", "Request was cancelled before connecting", {
      cause: signal.reason,
    });
  let socket,
    timer,
    sent = false;
  function deadline(ms) {
    clearTimeout(timer);
    timer = setTimeout(() => socket.destroy(new Error("Deadline elapsed")), ms);
    timer.unref();
  }
  try {
    socket = createConnection({ path, signal });
    // The async iterator propagates read failures. Also handle errors in
    // between connecting, sending the envelope and starting the iterator.
    socket.on("error", () => {});
    deadline(5000);
    await once(socket, "connect");
    deadline(Math.max(30, seconds + 10) * 1000);
    sent = true;
    await send(socket, data);
    const reader = frames(socket);
    const reply = await receive(reader);
    if (Object.keys(reply).length !== 1) unknown();
    if (Object.hasOwn(reply, "error")) failure(reply.error);
    if (!reply.ok || typeof reply.ok !== "object" || Array.isArray(reply.ok)) unknown();
    if (stdin === undefined) return reply.ok;
    // An early exit may race with a broken pipe. A terminal frame is definitive.
    const writer = writeInput(socket, stdin).catch(() => {
      if (!socket.destroyed) deadline(1000);
    });
    try {
      return await collect(reader, reply.ok.execution);
    } finally {
      socket.destroy();
      await writer;
    }
  } catch (error) {
    if (error instanceof AgentBoxError) throw error;
    if (!sent)
      throw new AgentBoxError("Unavailable", "Cannot connect to agentboxd", { cause: error });
    unknown(error);
  } finally {
    clearTimeout(timer);
    socket?.destroy();
  }
}

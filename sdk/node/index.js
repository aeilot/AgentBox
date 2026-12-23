import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { AgentBoxError, invalid, unknown, request } from "./transport.js";

export { AgentBoxError };

const invoke = Symbol("invoke");

function string(value, name) {
  if (typeof value !== "string" || !value) invalid(name + " required");
  return value;
}

function record(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) unknown();
  return value;
}

function config(value) {
  if (!record(value).id || !Number.isSafeInteger(value.version)) unknown();
  return Object.freeze(value);
}

export class Client {
  #socket;
  #token;
  constructor(socket, token) {
    this.#socket = string(socket, "socket");
    this.#token = string(token, "token");
  }
  static fromEnv() {
    return new Client(
      process.env.AGENTBOX_SOCKET,
      readFileSync(string(process.env.AGENTBOX_TOKEN_FILE, "AGENTBOX_TOKEN_FILE"), "utf8").trim(),
    );
  }
  [invoke](command, { requestId = randomUUID(), signal } = {}, stdin) {
    return request(
      this.#socket,
      this.#token,
      command,
      string(requestId, "requestId"),
      signal,
      stdin,
    );
  }
  async groups(options) {
    const result = await this[invoke]({ op: "groups" }, options);
    if (!Array.isArray(result.groups)) unknown();
    return result.groups.map(config);
  }
  async create({ name, cpu, memoryMiB, ...options }) {
    const reply = await this[invoke]({ op: "create", name, cpu, memory_mib: memoryMiB }, options);
    return new Group(this, reply);
  }
  async open(id, options) {
    const reply = await this[invoke]({ op: "open", group: id }, options);
    if (id !== reply.id) unknown();
    return new Group(this, reply);
  }
}

function handles(group, reply) {
  if (!Array.isArray(reply.agents)) unknown();
  return reply.agents.map((item) => new Agent(group, record(item)));
}

export class Group {
  #client;
  constructor(client, data) {
    this.#client = client;
    this.config = config(data);
    this.id = this.config.id;
    Object.freeze(this);
  }
  [invoke](command, options, stdin) {
    return this.#client[invoke]({ ...command, group: this.id }, options, stdin);
  }
  async stats(options) {
    const stats = await this[invoke]({ op: "stats" }, options);
    if (stats.config?.id !== this.id || !stats.usage || !stats.leases) unknown();
    return stats;
  }
  async resize({ cpu, memoryMiB, version = this.config.version, ...options }) {
    return config(
      await this[invoke]({ op: "resize", cpu, memory_mib: memoryMiB, version }, options),
    );
  }
  async agents(options) {
    return handles(this, await this[invoke]({ op: "agents" }, options));
  }
  async spawnMany(
    names,
    {
      image,
      network = "none",
      reuse = "none",
      warm = "prefer",
      vcpus = 1,
      guestMemoryMiB = 512,
      leaseSeconds = 120,
      timeoutSeconds = 60,
      requestId = randomUUID(),
      signal,
      ...extra
    },
  ) {
    if (Object.keys(extra).length || !Array.isArray(names) || !names.length)
      invalid("Invalid spawn options or names");
    const profile = {
      image,
      network,
      reuse,
      vcpus,
      guest_memory_mib: guestMemoryMiB,
      isolation: "microvm",
      sharing: "exclusive",
    };
    const reply = await this[invoke](
      { op: "spawn", names, profile, warm, lease_s: leaseSeconds, timeout_s: timeoutSeconds },
      { requestId, signal },
    );
    const agents = handles(this, reply);
    if (
      agents.length !== names.length ||
      agents.some((a, i) => a.name !== names[i] || a.batchId !== requestId)
    )
      unknown();
    return agents;
  }
  async spawn(name, options) {
    return (await this.spawnMany([name], options))[0];
  }
  async waitReclaimed(batchId, { timeoutSeconds = 120, ...options } = {}) {
    const reply = await this[invoke](
      { op: "reclaimed", batch: batchId, timeout_s: timeoutSeconds },
      options,
    );
    if (!Number.isSafeInteger(reply.destroyed) || !Number.isSafeInteger(reply.reset_verified))
      unknown();
    return reply;
  }
  async delete({ force = false, ...options } = {}) {
    await this[invoke]({ op: "delete", force }, options);
  }
  async require(name, signal) {
    const info = await this.#client[invoke]({ op: "info" }, { signal });
    if (info.capabilities?.[name] !== 1)
      throw new AgentBoxError("Unsupported", name + " unavailable");
  }
}

export class Agent {
  #group;
  constructor(group, { id, name, batch, expires_ms }) {
    if (!id || !name || !batch || !Number.isSafeInteger(expires_ms)) unknown();
    this.#group = group;
    this.id = id;
    this.name = name;
    this.batchId = batch;
    this.expiresMs = expires_ms;
    Object.freeze(this);
  }
  async run(
    argv,
    { stdin = new Uint8Array(), cwd, env, timeoutSeconds = 60, requestId, signal, ...extra } = {},
  ) {
    if (
      Object.keys(extra).length ||
      !Array.isArray(argv) ||
      !argv.length ||
      argv.some((v) => typeof v !== "string") ||
      !(stdin instanceof Uint8Array)
    )
      invalid("Expected argv strings and binary stdin");
    const command = { op: "exec", agent: this.id, argv: [...argv], timeout_s: timeoutSeconds };
    const data = Buffer.from(stdin);
    if (cwd !== undefined || env !== undefined) {
      const ctx = {};
      if (cwd !== undefined) ctx.cwd = string(cwd, "cwd");
      if (env !== undefined) {
        if (
          !env ||
          ![Object.prototype, null].includes(Object.getPrototypeOf(env)) ||
          Object.values(env).some((v) => typeof v !== "string")
        )
          invalid("Invalid environment");
        ctx.env = { ...env };
      }
      command.context = ctx;
      await this.#group.require("exec_context", signal);
    }
    return this.#group[invoke](command, { requestId, signal }, data);
  }
  async stop(options) {
    await this.#group[invoke]({ op: "stop", agent: this.id }, options);
  }
}

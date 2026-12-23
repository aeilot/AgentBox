import type { Buffer } from "node:buffer";

export interface RequestOptions {
  requestId?: string;
  signal?: AbortSignal;
}
export interface Config {
  readonly id: string;
  readonly name: string;
  readonly cpu: number;
  readonly memory_mib: number;
  readonly version: number;
  readonly state: string;
}
export interface Stats {
  config: Config;
  usage: {
    complete: boolean;
    cpu_us: number | null;
    memory_current_bytes: number | null;
    reserved_bytes: number;
    storage_bytes: number;
  };
  leases: { binding: number; leased: number; parked: number; draining: number; resetting: number };
}
export interface SpawnOptions extends RequestOptions {
  image: string;
  network?: string;
  reuse?: "none" | "fresh" | "global";
  warm?: "prefer" | "required";
  vcpus?: number;
  guestMemoryMiB?: number;
  leaseSeconds?: number;
  timeoutSeconds?: number;
}
export interface RunOptions extends RequestOptions {
  stdin?: Uint8Array;
  cwd?: string;
  env?: Readonly<Record<string, string>>;
  timeoutSeconds?: number;
}
export interface Completed {
  execution: string;
  code: number;
  stdout: Buffer;
  stderr: Buffer;
}
export class AgentBoxError extends Error {
  constructor(code: string, message: string, options?: ErrorOptions);
  readonly code: string;
}
export class Client {
  constructor(socket: string, token: string);
  static fromEnv(): Client;
  groups(options?: RequestOptions): Promise<Config[]>;
  create(
    options: RequestOptions & { name: string; cpu: number; memoryMiB: number },
  ): Promise<Group>;
  open(id: string, options?: RequestOptions): Promise<Group>;
}
export class Group {
  private constructor();
  readonly config: Config;
  readonly id: string;
  stats(options?: RequestOptions): Promise<Stats>;
  resize(
    options: RequestOptions & { cpu?: number; memoryMiB?: number; version?: number },
  ): Promise<Config>;
  agents(options?: RequestOptions): Promise<Agent[]>;
  spawn(name: string, options: SpawnOptions): Promise<Agent>;
  spawnMany(names: readonly string[], options: SpawnOptions): Promise<Agent[]>;
  waitReclaimed(
    batchId: string,
    options?: RequestOptions & { timeoutSeconds?: number },
  ): Promise<{ destroyed: number; reset_verified: number }>;
  delete(options?: RequestOptions & { force?: boolean }): Promise<void>;
}
export class Agent {
  private constructor();
  readonly id: string;
  readonly name: string;
  readonly batchId: string;
  readonly expiresMs: number;
  run(argv: readonly string[], options?: RunOptions): Promise<Completed>;
  stop(options?: RequestOptions): Promise<void>;
}

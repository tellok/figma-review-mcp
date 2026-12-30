import { setTimeout as sleep } from "node:timers/promises";
import yaml from "js-yaml";
import { z } from "zod";
import { zodToJsonSchema } from "zod-to-json-schema";
import { activity, rpc } from "./snapshots.js";
import { allExtractors, collapseSvgContainers, simplifyRawFigmaObject } from "./compat/extractors/index.js";

const schema = z.object({
  fileKey: z.string().max(128).regex(/^[a-zA-Z0-9]+$/),
  nodeId: z.string().max(160).regex(/^I?\d+[:-]\d+(?:;\d+[:-]\d+)*$/).optional(),
  depth: z.number().int().nonnegative().optional(),
}).strict();
type Args = z.infer<typeof schema>;
export const dataTool = {
  name: "get_figma_data",
  description: "Get Figma layout, content, visuals and components. If metadata.truncated, retry with a specific nodeId and smaller depth.",
  inputSchema: zodToJsonSchema(schema, { target: "openApi3", $refStrategy: "none" }),
};

class ReadError extends Error {}
class Retryable extends ReadError {
  constructor(readonly code: string, readonly retryAfter = 2, readonly detail: Record<string, unknown> = {}) {
    super(code);
  }
}
class RevisionMismatch extends Retryable {
  constructor() { super("revision_changed"); }
}

function milliseconds(value: string | undefined, fallback: number, max: number) {
  if (!value?.trim()) return fallback;
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 0 ? Math.min(max, n) : fallback;
}

// One deadline and one transient retry across all stages, including a racing save.
class ReadBudget {
  readonly signal = AbortSignal.timeout(milliseconds(process.env.FIGMA_READ_TIMEOUT_MS, 52000, 55000));
  private retried = false;
  async call(name: string, args: unknown, token: string): Promise<Record<string, any>> {
    const idempotent = ["design_head", "design_variant", "design_tree", "design_rest"].includes(name);
    try {
      const result = await rpc(name, args, token, this.signal);
      if (!idempotent || this.retried || result.state !== "error" || ![502, 503, 504].includes(result.status) ||
          result.retryAfter !== undefined) return result;
    } catch (err) {
      const code = (err as NodeJS.ErrnoException).code;
      if (this.signal.aborted) throw new Retryable("read_timeout");
      if (!code || !["ECONNRESET","ECONNREFUSED","ENOENT","EPIPE","ETIMEDOUT"].includes(code)) throw err;
      if (!idempotent || this.retried || code === "ETIMEDOUT") throw new Retryable("worker_unavailable");
    }
    this.retried = true;
    await sleep(150, undefined, { signal: this.signal });
    return this.call(name, args, token);
  }
}
const inFlight = new Map<string, Promise<unknown>>();
function share<T>(key: string, read: () => Promise<T>): Promise<T> {
  const pending = inFlight.get(key);
  if (pending) return pending as Promise<T>;
  if (inFlight.size >= 32) throw new Retryable("busy");
  const result = read().finally(() => inFlight.delete(key));
  inFlight.set(key, result);
  return result;
}

function format(raw: any, depth: number | undefined, truncated = false, omitted: string[] = []) {
  const { nodes, globalVars, ...metadata } = simplifyRawFigmaObject(raw, allExtractors, {
    maxDepth: depth, afterChildren: collapseSvgContainers,
  });
  const notice = { truncated: true, omittedNodeIds: omitted.slice(0, 32),
    hint: "Read individual nodeId values with a smaller depth." };
  const dump = (data: unknown) => process.env.OUTPUT_FORMAT === "json"
    ? JSON.stringify(data, null, 2) : yaml.dump(data);
  const text = dump({ metadata: truncated ? { ...metadata, ...notice } : metadata, nodes, globalVars });
  if (Buffer.byteLength(text) <= 512 * 1024) return { text, truncated };
  const roots = nodes.slice(0, 128).map(({ id, type, name }) => ({ id, type, name: name?.slice(0, 100) }));
  return { truncated: true, text: dump({ metadata: { name: raw.name?.slice(0, 100), ...notice },
    nodes: roots, globalVars: { styles: {} } }) };
}

type DesignArgs = Args & {
  ids?: string; version?: string; geometry?: string;
  plugin_data?: string; branch_data?: boolean;
};

function check(result: Record<string, any>) {
  if (result.error === "RevisionMismatch") throw new RevisionMismatch();
  if (result.state === "missing") throw new ReadError("Node not found");
  if (result.state === "too_large")
    throw new ReadError("truncated: response too large, specify smaller ids or depth");
  if (result.state !== "ready") {
    const status = result.status ?? /^HTTPError (\d{3})$/.exec(result.error)?.[1];
    if (result.state === "busy") throw new Retryable("busy");
    if (result.error === "ScannerKilled") throw new Retryable("scanner_killed", 5, { jobId: result.jobId });
    if (result.error === "SnapshotLost") throw new Retryable("snapshot_lost", 1);
    if (result.retryable || [408,429,500,502,503,504].includes(Number(status)))
      throw new Retryable(status ? "upstream_unavailable" : "worker_unavailable",
        result.retryAfter, { status, jobId: result.jobId });
    throw new ReadError(status ? "Figma HTTP " + status : "Design cache unavailable");
  }
}

async function read(tool: string, args: DesignArgs, token: string, budget: ReadBudget, previous?: string) {
  if (!process.env.SNAPSHOT_SOCKET) throw new ReadError("Design cache requires SNAPSHOT_SOCKET");
  const { fileKey, nodeId, depth, geometry, ids } = args;
  const simple = tool === dataTool.name;
  const paths = geometry === "paths";
  const latest = args.version === undefined;
  if (depth !== undefined && (!Number.isInteger(depth) || depth < 0))
    throw new ReadError("Invalid depth");
  if (geometry !== undefined && !paths) throw new ReadError("Invalid geometry");
  const probe = (maxAgeMs: number) => share(JSON.stringify(["head", token, fileKey, args.version, paths, maxAgeMs]),
    () => budget.call("design_head", { fileKey, version: args.version, paths, maxAgeMs }, token));
  const head = await probe(previous ? 0 : milliseconds(process.env.FIGMA_HEAD_TTL_MS, 0, 3000));
  check(head);
  if (head.latest !== latest || head.paths !== paths)
    throw new ReadError("Design cache mode mismatch");
  const { version, lastModified } = head;
  if (!z.string().datetime({ offset: true }).safeParse(lastModified).success)
    throw new ReadError("Invalid Figma lastModified");
  if (typeof version !== "string" || !/^\d{1,40}$/.test(version) ||
      (args.version !== undefined && args.version !== version))
    throw new ReadError("Figma version mismatch");
  const revision = JSON.stringify([version, lastModified]);
  if (revision === previous)
    throw new RevisionMismatch();
  const nodeIds = nodeId ? [nodeId] : ids?.replaceAll("-", ":").split(",").slice(0, 32) ?? [];
  const request = { ...args, tool, version, lastModified, latest, paths, nodeIds,
    depth: simple ? Math.min(64, depth === 0 && !nodeId ? 1 : depth ?? 64) : depth };
  // Figma's file-level ids include ancestors and dependencies. Cache these
  // exact projections and plugin/branch extensions separately from snapshots.
  const variant = args.plugin_data !== undefined || args.branch_data === true ||
    (tool === "figma_get_file" && ids !== undefined);
  const method = variant ? "design_variant" : simple ? "design_tree" : "design_rest";
  const result = share(JSON.stringify([token, request, depth]), async () => {
    const started = Date.now();
    let result = await budget.call(method, request, token);
    const hit = result.state === "ready" && result.cacheHit === true;
    if (variant) {
      await activity({fileKey, paths, nodeIds, head: args.version ? undefined : version}, token);
    } else if (result.state === "not_found") {
      const prepare = { fileKey, version, lastModified, latest, paths, observedHead: args.version ? undefined : version };
      const job = await share(JSON.stringify(["prepare", token, prepare]),
        () => budget.call("figma_prepare_snapshot", prepare, token));
      if (["busy", "failed", "error"].includes(job.state)) check(job);
      let delay = 100;
      while (result.state === "not_found") {
        try {
          await sleep(delay, undefined, { signal: budget.signal });
          delay = Math.min(1000, delay * 2);
          result = await budget.call(method, { ...request, waiting: true }, token);
        } catch (error) {
          if (!budget.signal.aborted) throw error;
          throw new Retryable("snapshot_pending", 2, {
            jobId: job.jobId, stage: result.stage ?? job.state, version, lastModified,
          });
        }
      }
    }
    check(result);
    if (result.latest !== latest || result.version !== version || result.lastModified !== lastModified || result.paths !== paths ||
        (!simple && (result.data?.version !== version || result.data?.lastModified !== lastModified)) ||
        (nodeId && result.data?.document?.id !== nodeId))
      throw new ReadError("Snapshot mismatch");
    // A long download may have started before the most recent edit.
    let validation = head;
    if (latest && Date.now() - started >= 5000) {
      validation = await probe(0);
      check(validation);
      if (validation.latest !== latest || validation.paths !== paths ||
          validation.version !== version || validation.lastModified !== lastModified)
        throw new RevisionMismatch();
    }
    let text: string;
    let truncated = !!result.truncated;
    if (simple) {
      const raw = nodeId ? { nodes: { [nodeId]: result.data } } : result.data;
      const output = format({ ...raw, name: head.name }, depth, truncated, result.omitted);
      text = output.text;
      truncated = output.truncated;
    } else {
      if (truncated && !result.data.name) result.data.name = head.name;
      text = JSON.stringify(result.data);
    }
    return { content: [{ type: "text" as const, text }],
      _meta: { cacheHit: hit, version, lastModified, latest, paths, truncated, cacheSource: variant ? "projection" : "snapshot",
        headCacheHit: validation.cacheHit === true, checkedAt: validation.checkedAt, headAgeMs: validation.headAgeMs,
        cacheReadMs: Date.now() - started } };
  });
  try {
    return await result;
  } catch (error) {
    // Re-probe after a racing save. Do not repeat an expensive full read
    // against a probe that still disagrees with the actual response.
    if (!(error instanceof RevisionMismatch) || previous !== undefined) throw error;
    return read(tool, args, token, budget, revision);
  }
}

export async function getData(input: unknown, token: string, tool = dataTool.name) {
  const budget = new ReadBudget();
  try {
    const args: DesignArgs = tool === dataTool.name ? schema.parse(input) : input as DesignArgs;
    if (args.nodeId) args.nodeId = args.nodeId.replaceAll("-", ":");
    return await read(tool, args, token, budget);
  } catch (error) {
    const retry = error instanceof Retryable ? error : budget.signal.aborted ? new Retryable("read_timeout") : null;
    if (retry) {
      // Some gateways map every isError result to INVALID_ARGUMENT. Return
      // asynchronous status just like the snapshot tools, without design data.
      const status = { state: retry.code === "snapshot_pending" ? "pending" : "unavailable",
        complete: false, retryable: true, error: retry.code, retryAfter: retry.retryAfter, ...retry.detail };
      return { content: [{ type: "text" as const, text: JSON.stringify(status) }], _meta: status };
    }
    const reason = error instanceof ReadError ? error.message :
      error instanceof z.ZodError ? "Invalid fileKey, nodeId or depth" : "Design cache read failed";
    return { isError: true, content: [{ type: "text" as const, text: "Error fetching file: " + reason }] };
  }
}

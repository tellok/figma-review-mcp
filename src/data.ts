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
class TooLarge extends Error {}
const inFlight = new Map<string, Promise<unknown>>();
function share<T>(key: string, read: () => Promise<T>): Promise<T> {
  const pending = inFlight.get(key);
  if (pending) return pending as Promise<T>;
  if (inFlight.size >= 32) throw new ReadError("Too many requests");
  const result = read().finally(() => inFlight.delete(key));
  inFlight.set(key, result);
  return result;
}

async function fetchFile(fileKey: string, suffix: string, token: string) {
  const res = await fetch("https://api.figma.com/v1/files/" + fileKey + suffix, {
    headers: { "X-Figma-Token": token, "Cache-Control": "no-cache" },
    cache: "no-store", redirect: "error", signal: AbortSignal.timeout(15000),
  });
  if (!res.ok) {
    await res.body?.cancel();
    if (res.status === 429)
      await activity({ fileKey, retryAfter: res.headers.get("retry-after") }, token);
    throw new ReadError("Failed to make request to Figma API endpoint: Fetch failed with status " + res.status);
  }
  const chunks: Buffer[] = [];
  let total = 0;
  for await (const chunk of res.body!) {
    total += chunk.length;
    if (total > 2 * 1024 * 1024) throw new TooLarge();
    chunks.push(Buffer.from(chunk));
  }
  const data = JSON.parse(Buffer.concat(chunks).toString());
  if (typeof data.version !== "string" || !/^\d{1,40}$/.test(data.version))
    throw new ReadError("Invalid Figma version");
  return data;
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
  if (Buffer.byteLength(text) <= 512 * 1024) return text;
  const roots = nodes.slice(0, 128).map(({ id, type, name }) => ({ id, type, name: name?.slice(0, 100) }));
  return dump({ metadata: { name: raw.name?.slice(0, 100), ...notice },
    nodes: roots, globalVars: { styles: {} } });
}

// A bounded direct read serves standalone clients and cold scoped misses.
async function direct(args: Args, token: string, head: any) {
  const { fileKey, nodeId, depth } = args;
  for (const limit of new Set([depth || 64, 1])) {
    try {
      const suffix = (nodeId ? "/nodes?ids=" + encodeURIComponent(nodeId) + "&" : "?")
        + "version=" + head.version + "&depth=" + Math.min(limit, 64);
      const raw = !nodeId && limit === 1 ? structuredClone(head) : await fetchFile(fileKey, suffix, token);
      if (raw.version !== head.version) throw new ReadError("Figma version mismatch");
      const root = nodeId ? raw.nodes?.[nodeId]?.document : raw.document;
      if (!root || (nodeId && root.id !== nodeId)) throw new ReadError("Node not found");
      const queue = [[root, 0]] as [any, number][];
      let truncated = limit === 1 && (depth ?? 64) > 1;
      const omitted: string[] = [];
      for (const [node, level] of queue) {
        if (level >= 64 && (depth ?? Infinity) > 64) truncated = true;
        if (!node.children) continue;
        const room = level >= 64 ? 0 : 1200 - queue.length;
        if (node.children.length > room) {
          truncated = true;
          if (omitted.length < 32) omitted.push(...node.children.slice(room, room + 32).map((n: any) => n.id));
          node.children = node.children.slice(0, room);
        }
        for (const child of node.children) queue.push([child, level + 1]);
      }
      return format(raw, depth, truncated, omitted);
    } catch (error) {
      if (!(error instanceof TooLarge)) throw error;
    }
  }
  throw new TooLarge();
}

async function read(args: Args, token: string) {
  const { fileKey, nodeId, depth } = args;
  // Share only overlapping probes. Later calls must observe edits and revoked access.
  const head = await share(JSON.stringify(["head", token, fileKey]),
    () => fetchFile(fileKey, "?depth=1", token));
  const version = head.version;
  const request = { fileKey, version, paths: false, nodeId, nodeIds: nodeId ? [nodeId] : [],
    depth: Math.min(64, depth === 0 && !nodeId ? 1 : depth ?? 64) };
  return share(JSON.stringify(["data", token, request, depth]), async () => {
    if (process.env.SNAPSHOT_SOCKET) {
      const lookup = () => rpc("design_tree", request, token);
      let result = await lookup().catch(() => null);
      if (result?.state === "not_found") {
        const job = await rpc("figma_prepare_snapshot",
          { fileKey, version, paths: false, observedHead: version }, token).catch(() => null);
        if (job && !nodeId && depth !== 1 && job.state !== "busy") {
          const deadline = Date.now() + 30000;
          do {
            await sleep(250);
            result = await lookup().catch(() => null);
          } while (result?.state === "not_found" && Date.now() < deadline);
        }
      }
      if (result?.state === "ready") {
        if (result.version !== version || result.paths !== false ||
            (nodeId && result.data?.document?.id !== nodeId))
          throw new ReadError("Snapshot mismatch");
        const raw = nodeId ? { nodes: { [nodeId]: result.data } } : result.data;
        return format({ ...raw, name: head.name }, depth, result.truncated, result.omitted);
      }
      if (result?.state === "missing") throw new ReadError("Node not found");
    }
    return direct(args, token, head);
  });
}

export async function getData(input: unknown, token: string) {
  try {
    const args = schema.parse(input);
    args.nodeId = args.nodeId?.replaceAll("-", ":");
    return { content: [{ type: "text" as const, text: await read(args, token) }] };
  } catch (error) {
    const reason = error instanceof ReadError ? error.message :
      error instanceof TooLarge ? "truncated: response too large, specify a smaller nodeId" :
      error instanceof z.ZodError ? "Invalid fileKey, nodeId or depth" : "Figma read failed";
    return { isError: true, content: [{ type: "text" as const, text: "Error fetching file: " + reason }] };
  }
}

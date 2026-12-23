import { request } from "node:http";
import { z } from "zod";
import { zodToJsonSchema } from "zod-to-json-schema";

const fileKey = z.string().regex(/^[a-zA-Z0-9_-]{1,128}$/);
const version = z
  .string()
  .regex(/^[0-9]{1,40}$/)
  .describe("Exact Figma version ID as a decimal string");
const paths = z
  .boolean()
  .optional()
  .describe(
    "Include vector paths when downloading. Default false. Keep identical when polling.",
  );
const nodeIds = z.array(z.string().min(1).max(160)).min(1).max(32);
const offset = z.number().int().nonnegative().optional();
const snapshot = { fileKey, version, paths };
const target = z
  .string()
  .regex(/^(latest|[0-9]{1,40})$/)
  .describe(
    "Exact version ID or latest to check Figma live before reading cached results.",
  );
const pair = {
  fileKey,
  fromVersion: version,
  toVersion: target,
  paths,
  nodeIds: nodeIds
    .optional()
    .describe("Optional subtree roots. Omit for the entire document."),
  offset,
  limit: z.number().int().min(1).max(50).optional(),
};
const nodeId = z.string().regex(/^[0-9I:;_-]{1,160}$/);
const roots = { fromNodeId: nodeId, toNodeId: nodeId };
const choice = z
  .object({ id: nodeId, label: z.string().min(1).max(40) })
  .strict();
const variants = z
  .object({
    states: z.array(choice).max(3).optional(),
    ticker: z
      .object({ anchor: nodeId, items: z.array(choice).min(1).max(3) })
      .strict()
      .optional(),
  })
  .strict()
  .optional()
  .describe(
    "Optional right-side render alternatives. States replace the whole card. Ticker items overlay the anchor inside the original right node. Comparisons always use the original roots.",
  );
const definitions: Record<string, [string, z.AnyZodObject]> = {
  figma_compare_nodes: [
    "Compare two subtrees in one file. Same version compares design alternatives. Different IDs use heuristic matching. Poll with pinned versions and follow nextOffset.",
    z.object({ ...pair, ...roots }).omit({ nodeIds: true }),
  ],
  figma_generate_diff_preview: [
    "Generate offline interactive HTML for two nodes or whole version changes. Poll until ready with pinned versions. Concatenate html strings using nextOffset until null. Use both node IDs or neither.",
    z.object({
      fileKey,
      fromVersion: version,
      toVersion: target,
      paths,
      offset,
      variants,
      fromNodeId: nodeId.optional(),
      toNodeId: nodeId.optional(),
    }),
  ],
  figma_prepare_snapshot: [
    "Queue or check an immutable file snapshot and disk index.",
    z.object(snapshot),
  ],
  figma_get_snapshot_info: [
    "Read cached version, bytes, digest, node and page counts.",
    z.object(snapshot),
  ],
  figma_compare_versions: [
    "Compare recursively. For current changes pass toVersion=latest. Pin returned resolvedToVersion for polling and pagination. A lookup error never returns cached data.",
    z.object(pair),
  ],
  figma_compare_result: [
    "Get status or changes. Pin numeric resolvedToVersion for polls and pages, preserving scope and paths. latest performs a new live check. Follow nextOffset until null.",
    z.object(pair),
  ],
  figma_read_nodes: [
    "Get indexed nodes with child IDs and compact values. Large properties are summarized.",
    z.object({ ...snapshot, nodeIds }),
  ],
  figma_download_snapshot: [
    "Issue a private 15-minute ticket for a cached version or read one bounded chunk using ticket and byte offset. Keep ticket secret.",
    z.object({
      fileKey: fileKey.optional(),
      version: version.optional(),
      paths,
      ticket: z.string().max(100).optional(),
      offset,
    }),
  ],
};

export const snapshotTools = process.env.SNAPSHOT_SOCKET
  ? Object.entries(definitions).map(([name, [description, schema]]) => ({
      name,
      description,
      inputSchema: zodToJsonSchema(schema.strict(), { target: "openApi3", $refStrategy: "none" }),
    }))
  : [];

export async function snapshotRequest(
  name: string,
  args: unknown,
  token: string,
): Promise<unknown> {
  const parsed = definitions[name][1].strict().parse(args);
  if (parsed.toVersion !== "latest") return rpc(name, parsed, token);
  // A changing target cannot safely address page N of a previous comparison.
  if (parsed.offset)
    return {
      state: "error",
      complete: false,
      error: "pin_resolved_version_for_pagination",
    };

  let head;
  try {
    const response = await fetch(
      `https://api.figma.com/v1/files/${parsed.fileKey}/versions?page_size=1`,
      {
        headers: { "X-Figma-Token": token, "Cache-Control": "no-cache" },
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(15000),
      },
    );
    if (!response.ok) {
      await response.body?.cancel();
      return {
        state: "error",
        complete: false,
        error: "latest_lookup_failed",
        status: response.status,
        retryAfter: response.headers.get("retry-after"),
      };
    }
    const history = z
      .object({
        versions: z
          .array(
            z.object({
              id: version,
              created_at: z.string().datetime({ offset: true }),
            }),
          )
          .nonempty(),
      })
      .parse(await response.json());
    head = history.versions[0];
  } catch {
    return { state: "error", complete: false, error: "latest_lookup_failed" };
  }
  const checkedAt = new Date().toISOString();
  const result = await rpc(name, { ...parsed, toVersion: head.id }, token);
  if (
    result.state === "ready" &&
    (result.snapshots?.[0]?.version !== parsed.fromVersion ||
      result.snapshots?.[1]?.version !== head.id)
  ) {
    return {
      state: "error",
      complete: false,
      error: "snapshot_version_mismatch",
    };
  }
  return {
    ...result,
    resolvedToVersion: head.id,
    resolvedCreatedAt: head.created_at,
    checkedAt,
  };
}

function rpc(
  name: string,
  args: unknown,
  token: string,
): Promise<Record<string, any>> {
  const body = JSON.stringify({ name, args });
  return new Promise((resolve, reject) => {
    const req = request(
      {
        socketPath: process.env.SNAPSHOT_SOCKET,
        path: "/rpc",
        method: "POST",
        headers: {
          "X-Figma-Token": token,
          "Content-Length": Buffer.byteLength(body),
        },
        timeout: 15000,
      },
      (res) => {
        let data = "";
        res.setEncoding("utf8");
        res.on("data", (s) => {
          data += s;
          if (data.length > 1024 * 1024)
            res.destroy(new Error("Snapshot result too large"));
        });
        res.on("error", reject);
        res.on("end", () => {
          try {
            resolve(JSON.parse(data));
          } catch {
            reject(new Error("Invalid snapshot response"));
          }
        });
      },
    );
    req.on("timeout", () => req.destroy(new Error("Snapshot service timeout")));
    req.on("error", reject);
    req.end(body);
  });
}

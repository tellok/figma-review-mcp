import { Agent, request } from "node:http";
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
  jobId: z.string().regex(/^[0-9a-f]{64}$/).optional().describe(
    "Keep the file, numeric versions, paths and scope fixed. Pass jobId on polls and pages. After a ready first page, positive offsets in page, compact or overview read that frozen result for up to 15 minutes without rechecking Figma access. To refresh or recover, restart at offset 0 without jobId.",
  ),
  paths,
  nodeIds: nodeIds
    .optional()
    .describe("Optional subtree roots. Omit for the entire document."),
  offset,
  groupBy: z.enum(["frame", "page", "module"]).optional().describe("Overview groups by nearest frame (default), page or module (outer section/frame). In compact, opt in to groupId."),
  changeIds: nodeIds.optional().describe("Required for detail only. 1-32 exact changed node IDs from compact, independent of subtree scope."),
  limit: z.number().int().min(1).max(50).optional().describe("Paginated views: default 10, maximum 50, approximately 48 KB. Follow nextOffset."),
  view: z.enum(["page", "summary", "export", "overview", "compact", "detail"]).optional().describe("Default page. overview lists all groups with counts. compact lists IDs, names, fields and categories. detail looks up changeIds. summary covers every change. export issues a private gzip JSONL ticket for all rows."),
};
const definitions: Record<string, [string, z.AnyZodObject]> = {
  figma_prepare_snapshot: [
    "Queue or check an immutable file snapshot and disk index.",
    z.object(snapshot),
  ],
  figma_get_snapshot_info: [
    "Read cached version, bytes, digest, node and page counts.",
    z.object(snapshot),
  ],
  figma_compare_versions: [
    "Compare by stable ID. Use overview for all groups, compact for a light list, detail with changeIds for specific rows, summary for totals or export for all rows. Page limit 1-50 (default 10). For current changes pass toVersion=latest. Pin returned resolvedToVersion and jobId for polling and pagination. A lookup error never returns cached data.",
    z.object(pair),
  ],
  figma_compare_result: [
    "Reuse a comparison. Paginate overview or compact and pass exact changeIds to detail. view=summary counts all changes; export returns a private gzip JSONL ticket; page limit 1-50 (default 10). Pin numeric resolvedToVersion and jobId for polls and pages, preserving scope and paths. latest performs a new live check. Follow nextOffset until null.",
    z.object(pair),
  ],
  figma_read_nodes: [
    "Get indexed nodes with child IDs and compact values. Large properties are summarized.",
    z.object({ ...snapshot, nodeIds }),
  ],
  figma_download_snapshot: [
    "Issue a private 15-minute ticket for a cached version or read one bounded snapshot or comparison export chunk using ticket and byte offset. Keep ticket secret.",
    z.object({
      fileKey: fileKey.optional(),
      version: version.optional(),
      paths,
      ticket: z.string().max(100).optional(),
      offset,
    }),
  ],
};

const strictSchemas = Object.fromEntries(
  Object.entries(definitions).map(([name, [, schema]]) => [name, schema.strict()]),
);

export const snapshotTools = process.env.SNAPSHOT_SOCKET || process.env.MCP_TRANSPORT === "http"
  ? Object.entries(definitions).map(([name, [description]]) => ({
      name,
      description,
      inputSchema: zodToJsonSchema(strictSchemas[name], { target: "openApi3", $refStrategy: "none" }),
    }))
  : [];

export async function snapshotRequest(
  name: string,
  args: unknown,
  token: string,
): Promise<unknown> {
  const parsed = strictSchemas[name].parse(args);
  if ((parsed.view === "detail") !== (parsed.changeIds !== undefined))
    throw new Error("changeIds is required only for detail");
  if (parsed.groupBy !== undefined && !["overview", "compact"].includes(parsed.view))
    throw new Error("groupBy requires overview or compact");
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
      if (response.status === 401 || response.status === 403)
        await activity({ fileKey: parsed.fileKey, accessDenied: response.status }, token);
      await response.body?.cancel();
      if (response.status === 429)
        await activity({ fileKey: parsed.fileKey, retryAfter: response.headers.get("retry-after") }, token);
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
  const result = await rpc(name, { ...parsed, toVersion: head.id, observedHead: head.id }, token);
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

// Private best-effort telemetry. An unavailable worker must not break REST reads.
export async function activity(args: unknown, token: string) {
  if (process.env.SNAPSHOT_SOCKET)
    await rpc("activity", args, token).catch(() => undefined);
}

const rpcAgent = new Agent({ keepAlive: true, keepAliveMsecs: 1000, maxSockets: 4 });

export function rpc(
  name: string,
  args: unknown,
  token: string,
  signal?: AbortSignal,
): Promise<Record<string, any>> {
  const body = JSON.stringify({ name, args });
  return new Promise((resolve, reject) => {
    const req = request(
      {
        agent: rpcAgent,
        signal,
        socketPath: process.env.SNAPSHOT_SOCKET,
        path: "/rpc",
        method: "POST",
        headers: {
          "X-Figma-Token": token,
          "Content-Length": Buffer.byteLength(body),
        },
        // The worker overlaps comparison probes. Each endpoint may use a
        // second 15 s request for wide documents before accessing disk.
        timeout: name === "activity" ? 500 : name.startsWith("design_") ? 25000 : 35000,
      },
      (res) => {
        const chunks: Buffer[] = [];
        let total = 0;
        res.on("data", (chunk: Buffer) => {
          total += chunk.length;
          if (total > (name === "design_rest" || name === "design_variant" ? 7 : 1) * 1024 * 1024) {
            res.destroy(new Error("Snapshot result too large"));
            return;
          }
          chunks.push(chunk);
        });
        res.on("error", reject);
        res.on("end", () => {
          try {
            const text =
              chunks.length === 1
                ? chunks[0].toString("utf8")
                : Buffer.concat(chunks, total).toString("utf8");
            resolve(JSON.parse(text));
          } catch {
            reject(new Error("Invalid snapshot response"));
          }
        });
      },
    );
    req.on("timeout", () => req.destroy(Object.assign(new Error("Snapshot service timeout"), { code: "ETIMEDOUT" })));
    req.on("error", reject);
    req.end(body);
  });
}

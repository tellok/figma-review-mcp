import { dataTool, getData } from "./src/data.js";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import {
  CallToolRequestSchema,
  ListToolsRequestSchema,
} from "@modelcontextprotocol/sdk/types.js";
import { z } from "zod";
import { zodToJsonSchema } from "zod-to-json-schema";
import { activity, snapshotRequest, snapshotTools } from "./src/snapshots.js";

const apiKey = process.env.FIGMA_API_KEY;
if (!apiKey) throw Error("Set FIGMA_API_KEY");
const key = z.string().regex(/^[\w-]{1,128}$/);
const file = {
  fileKey: key,
  ids: z.string().optional(),
  depth: z.number().optional(),
  version: z.string().optional(),
  geometry: z.string().optional(),
  plugin_data: z.string().optional(),
};
const cursor = z.number().optional();
const routes: Record<string, [string, string, z.AnyZodObject]> = {
  figma_get_file: [
    "cache",
    "Read a current or historical Figma document. Use depth or ids for large documents.",
    z.object({ ...file, branch_data: z.boolean().optional() }),
  ],
  figma_get_file_nodes: [
    "cache",
    "Read nodes by comma-separated IDs at an optional version.",
    z.object({ ...file, ids: z.string() }),
  ],
  figma_get_file_versions: [
    "/versions",
    "List file save points, newest first.",
    z.object({
      fileKey: key,
      page_size: cursor,
      before: cursor,
      after: cursor,
    }),
  ],
  figma_get_comments: [
    "/comments",
    "Read comments, optionally as Markdown.",
    z.object({ fileKey: key, as_md: z.boolean().default(false) }),
  ],
};
const catalog = [
  ...Object.entries(routes).map(([name, [, description, schema]]) => ({
    name,
    description,
    inputSchema: zodToJsonSchema(schema.strict(), { target: "openApi3", $refStrategy: "none" }),
  })),
  ...snapshotTools,
  dataTool,
];
async function metadata(name: string, args: unknown) {
  const [suffix, , schema] = routes[name];
  if (suffix !== "/versions" && suffix !== "/comments") throw Error("Metadata only");
  const { fileKey, ...params } = schema.strict().parse(args);
  const url = new URL("https://api.figma.com/v1/files/" + fileKey + suffix);
  for (const [k, v] of Object.entries(params))
    if (v !== undefined) url.searchParams.set(k, String(v));
  const res = await fetch(url, {
    headers: { "X-Figma-Token": apiKey! },
    redirect: "error",
    signal: AbortSignal.timeout(90000),
  });
  if (!res.ok) {
    await res.body?.cancel();
    if (res.status === 429)
      await activity({ fileKey, retryAfter: res.headers.get("retry-after") }, apiKey!);
    throw Error(
      "Figma HTTP " +
        res.status +
        " retry-after " +
        (res.headers.get("retry-after") ?? "unknown"),
    );
  }
  const chunks: Buffer[] = [];
  let bytes = 0;
  for await (const chunk of res.body!) {
    bytes += chunk.length;
    if (bytes > 6 * 1024 * 1024)
      throw Error(
        "File response over 6 MiB. Use figma_compare_versions or smaller node batches.",
      );
    chunks.push(Buffer.from(chunk));
  }
  const result = JSON.parse(Buffer.concat(chunks).toString());
  const head = suffix === "/versions" && !params.before && !params.after
    ? result.versions?.[0]?.id : undefined;
  await activity({
    fileKey, paths: false, head,
  }, apiKey!);
  return result;
}
const server = new Server(
  { name: "figma-review", version: "1.3.2" },
  { capabilities: { tools: {} } },
);
server.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: catalog,
}));
server.setRequestHandler(
  CallToolRequestSchema,
  async ({ params: { name, arguments: args } }) => {
    if (!catalog.some((t) => t.name === name)) throw Error("Unknown tool");
    if (name === dataTool.name) return getData(args, apiKey);
    if (name === "figma_get_file" || name === "figma_get_file_nodes")
      return getData(routes[name][2].strict().parse(args), apiKey, name);
    const result = Object.hasOwn(routes, name)
      ? await metadata(name, args)
      : await snapshotRequest(name, args, apiKey);
    return { content: [{ type: "text", text: JSON.stringify(result) }] };
  },
);
await server.connect(new StdioServerTransport());

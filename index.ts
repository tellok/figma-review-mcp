import { imageTool, exportImages } from "./src/images.js";
import { capabilities, guide, hint, readGuide, registerSkills } from "./src/skills.js";
import { dataTool, getData } from "./src/data.js";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import type { Endpoint } from "./src/http.js";
import {
  CallToolRequestSchema,
  ListToolsRequestSchema,
} from "@modelcontextprotocol/sdk/types.js";
import { z } from "zod";
import { zodToJsonSchema } from "zod-to-json-schema";
import { activity, snapshotRequest, snapshotTools } from "./src/snapshots.js";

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
  imageTool,
  guide,
];
async function metadata(name: string, args: unknown, apiKey: string) {
  const [suffix, , schema] = routes[name];
  if (suffix !== "/versions" && suffix !== "/comments") throw Error("Metadata only");
  const { fileKey, ...params } = schema.strict().parse(args);
  const url = new URL("https://api.figma.com/v1/files/" + fileKey + suffix);
  for (const [k, v] of Object.entries(params))
    if (v !== undefined) url.searchParams.set(k, String(v));
  const res = await fetch(url, {
    headers: { "X-Figma-Token": apiKey },
    redirect: "error",
    signal: AbortSignal.timeout(90000),
  });
  if (!res.ok) {
    if (res.status === 401 || res.status === 403)
      await activity({ fileKey, accessDenied: res.status }, apiKey);
    await res.body?.cancel();
    if (res.status === 429)
      await activity({ fileKey, retryAfter: res.headers.get("retry-after") }, apiKey);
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
  }, apiKey);
  return result;
}
function createMcpServer(endpoint: Endpoint | "stdio", apiKey: string) {
  const tools = endpoint === "stdio" ? catalog : catalog
    .filter(t => endpoint === "/compat" ? t.name === dataTool.name : t.name !== dataTool.name)
    .map(t => ({ ...t, annotations: t.name === guide.name ? guide.annotations : { readOnlyHint: true } }));
  const server = new Server(
    { name: "figma-review", version: "1.8.1" },
    endpoint === "/compat" ? { capabilities: { tools: {} } } : { capabilities, instructions: hint },
  );
  if (endpoint !== "/compat") registerSkills(server);
  server.setRequestHandler(ListToolsRequestSchema, async () => ({
    tools,
  }));
  server.setRequestHandler(
    CallToolRequestSchema,
    async ({ params: { name, arguments: args } }) => {
      if (!tools.some((t) => t.name === name)) throw Error("Unknown tool");
      if (name === guide.name) return readGuide(args);
      if (name === dataTool.name) return getData(args, apiKey);
      if (name === "figma_get_file" || name === "figma_get_file_nodes")
        return getData(routes[name][2].strict().parse(args), apiKey, name);
      const result = name === imageTool.name ? await exportImages(args, apiKey)
        : Object.hasOwn(routes, name)
        ? await metadata(name, args, apiKey)
        : await snapshotRequest(name, args, apiKey);
      return { content: [{ type: "text", text: JSON.stringify(result) }] };
    },
  );
  return server;
}

async function start() {
  const mode = process.env.MCP_TRANSPORT ?? "stdio";
  if (mode === "http") {
    process.env.SNAPSHOT_SOCKET ||= "/ipc/snapshot.sock";
    const { listenHttp } = await import("./src/http.js");
    return listenHttp(createMcpServer);
  }
  if (mode !== "stdio") throw Error("MCP_TRANSPORT must be http or stdio");
  const apiKey = process.env.FIGMA_API_KEY;
  if (!apiKey) throw Error("Set FIGMA_API_KEY");
  const { StdioServerTransport } = await import("@modelcontextprotocol/sdk/server/stdio.js");
  await createMcpServer("stdio", apiKey).connect(new StdioServerTransport());
  return undefined;
}

if (process.argv.includes("--with-worker")) {
  process.env.SNAPSHOT_SOCKET = "/ipc/snapshot.sock";
  const { supervise } = await import("./src/worker.js");
  await supervise(start);
} else {
  await start();
}

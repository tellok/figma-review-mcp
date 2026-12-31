import { z } from "zod";
import { zodToJsonSchema } from "zod-to-json-schema";

const nodeId = z.string().trim().max(128).regex(/^I?\d+[:-]\d+(;\d+[:-]\d+)*$/);
const input = z.object({
  fileKey: z.string().regex(/^[\w-]{1,128}$/),
  version: z.string().regex(/^\d{1,40}$/).optional().describe("Exact Figma version ID as a string. Omit for current."),
  ids: z.union([z.string().max(4096), z.array(nodeId).min(1).max(32)])
    .describe("One node ID, comma-separated IDs, or an array of up to 32 node IDs."),
  format: z.enum(["png","jpg","svg","pdf","PNG","JPG","SVG","PDF"]).default("png"),
  scale: z.number().min(0.01).max(4).default(1),
  use_absolute_bounds: z.boolean().default(false),
}).strict();

export const imageTool = {
  name: "figma_export_node_images",
  description: "Render current or versioned Figma nodes as PNG, JPG, SVG or PDF. Returns private temporary URLs or per-node errors. Absolute bounds use node dimensions, not an arbitrary crop rectangle.",
  inputSchema: zodToJsonSchema(input, { target: "openApi3", $refStrategy: "none" }),
};

export async function exportImages(args: unknown, apiKey: string, request = fetch) {
  const { fileKey, version, ids, format, scale, use_absolute_bounds } = input.parse(args);
  const list = typeof ids === "string" ? z.array(nodeId).max(32).parse(ids.split(",")) : ids;
  const nodes = [...new Set(list.map(id => id.replaceAll("-", ":")))];
  const signal = AbortSignal.timeout(90000);

  async function get(path: string, query: Record<string, string>) {
    const url = new URL(path, "https://api.figma.com");
    url.search = new URLSearchParams(query).toString();
    if (version !== undefined) url.searchParams.set("version", version);
    if (url.href.length > 8000) throw Error("Use a smaller node batch");
    const res = await request(url, {
      headers: { "X-Figma-Token": apiKey }, redirect: "error", signal,
    }).catch(() => { throw Error("Figma image request failed"); });
    if (!res.ok) {
      await res.body?.cancel();
      const retry = res.headers.get("retry-after");
      throw Error("Figma HTTP " + res.status + (retry && /^\d+$/.test(retry) ? " retry-after " + retry : ""));
    }
    const chunks: Buffer[] = [];
    let bytes = 0;
    for await (const chunk of res.body!) {
      bytes += chunk.length;
      if (bytes > 6 * 1024 * 1024) throw Error("Response too large. Use a smaller node batch.");
      chunks.push(Buffer.from(chunk));
    }
    try {
      return JSON.parse(Buffer.concat(chunks).toString());
    } catch {
      throw Error("Invalid Figma response");
    }
  }

  // The images endpoint does not normally echo the version. Verify the save
  // point independently and exclude IDs absent at that version before rendering.
  let render = nodes;
  if (version !== undefined) {
    const meta = await get("/v1/files/" + fileKey + "/nodes", { ids: nodes.join(","), depth: "1" });
    if (meta?.version !== version || !meta.nodes) throw Error("Could not verify requested Figma version");
    render = nodes.filter(id => meta.nodes[id]?.document?.id === id);
  }
  const options = { format: format.toLowerCase(), scale, use_absolute_bounds };
  const images = new Map<string, unknown>();
  if (render.length) {
    const data = await get("/v1/images/" + fileKey, {
      ids: render.join(","), format: options.format, scale: String(scale),
      use_absolute_bounds: String(use_absolute_bounds),
    });
    if (version && data?.version !== undefined && data.version !== version)
      throw Error("Figma render version mismatch");
    if (data?.err || !data?.images || typeof data.images !== "object" || Array.isArray(data.images))
      throw Error("Invalid Figma image response");
    for (const id of render) images.set(id, data.images[id]);
  }
  const results = nodes.map(id => {
    if (!images.has(id)) return { id, error: "Node unavailable at requested version" };
    const url = images.get(id);
    const parsed = typeof url === "string" ? URL.parse(url) : null;
    return parsed?.protocol === "https:" && !parsed.username && !parsed.password
      ? { id, url } : { id, error: "No usable image returned for node" };
  });
  return { requestedVersion: version ?? null, ...options, results };
}

import { timingSafeEqual } from "node:crypto";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { join } from "node:path";
import type { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";

const host = "127.0.0.1";
const port = 18283;
export type Endpoint = "/mcp" | "/compat";

function secret(dir: string, name: string) {
  const value = readFileSync(join(dir, name), "utf8").trim();
  if (!/^[!-~]{1,4096}$/.test(value)) throw Error("Invalid secret file: " + name);
  return value;
}

export function listenHttp(makeServer: (endpoint: Endpoint, apiKey: string) => Server) {
  const dir = process.env.MCP_SECRET_DIR || "/run/figma";
  const token = Buffer.from(secret(dir, "token"));
  const apiKey = secret(dir, "api-key");
  const http = createServer({ headersTimeout: 10000, requestTimeout: 30000 }, async (req, res) => {
    res.setHeader("Cache-Control", "no-store");
    function reject(status: number) {
      res.setHeader("Connection", "close");
      res.writeHead(status).end();
    }
    const headers = req.headersDistinct;
    if (headers.host?.length !== 1 || headers.host[0] !== host + ":" + port || headers.origin)
      return reject(403);
    if (req.url === "/live" && req.method === "GET") {
      res.writeHead(200, { "Content-Type": "application/json" }).end('{"ok":true}');
      return;
    }
    if (req.url !== "/mcp" && req.url !== "/compat") return reject(404);
    const bearer = headers.authorization?.length === 1
      ? /^Bearer ([!-~]+)$/i.exec(headers.authorization[0])?.[1] : undefined;
    if (!bearer || bearer.length !== token.length || !timingSafeEqual(Buffer.from(bearer), token)) {
      res.setHeader("WWW-Authenticate", "Bearer");
      return reject(401);
    }
    // Stateless MCP supports POST with JSON responses. No standalone SSE or sessions.
    if (req.method !== "POST") {
      res.setHeader("Allow", "POST");
      return reject(405);
    }

    // Isolate JSON-RPC request IDs across clients. Business caches and the
    // worker socket pool remain shared within the process.
    const server = makeServer(req.url, apiKey);
    const transport = new StreamableHTTPServerTransport({
      sessionIdGenerator: undefined,
      enableJsonResponse: true,
      maxRequestBodySize: 64 * 1024,
    });
    res.once("close", () => { void server.close().catch(() => {}); });
    try {
      await server.connect(transport);
      await transport.handleRequest(req, res);
    } catch {
      if (!res.headersSent) reject(500);
      else res.destroy();
    }
  });
  http.listen(port, host);
  return http;
}

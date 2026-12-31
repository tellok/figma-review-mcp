import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer, request } from "node:http";
import { once } from "node:events";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { setTimeout as sleep } from "node:timers/promises";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

const base = "http://127.0.0.1:18283";
const auth = { Authorization: "Bearer local-test-token" };
const headers = { ...auth, Accept: "application/json, text/event-stream", "Content-Type": "application/json" };
function send(path, method = "POST", extra = {}, body = "{}") {
  return new Promise((resolve, reject) => {
    const req = request(base + path, { method, headers: { ...headers, ...extra } }, res => {
      let text = "";
      res.setEncoding("utf8").on("data", chunk => text += chunk);
      res.on("end", () => resolve({ status: res.statusCode, text, headers: res.headers }));
    });
    req.on("error", reject);
    req.end(method === "POST" ? body : undefined);
  });
}

test("native Streamable HTTP with two isolated catalogs and a shared worker", {timeout: 20000}, async t => {
  const dir = mkdtempSync(tmpdir() + "/fig-http-");
  const socket = dir + "/snapshot.sock";
  const calls = [];
  const worker = createServer(async (req, res) => {
    let body = "";
    for await (const data of req) body += data;
    const { name, args } = JSON.parse(body);
    calls.push([name, args, req.headers["x-figma-token"]]);
    const head = { state: "ready", version: "42", lastModified: "2026-01-01T00:00:00Z",
      latest: true, paths: false, name: "Fixture" };
    if (name === "design_head") return res.end(JSON.stringify(head));
    if (name === "design_tree" && args.depth <= 2) {
      const root = { id: "1:2", type: "FRAME", clipsContent: false, name: "Root", layoutMode: "VERTICAL" };
      const row = { id: "2:3", type: "FRAME", clipsContent: false, name: "Row", layoutMode: "HORIZONTAL",
        primaryAxisAlignItems: "CENTER", counterAxisAlignItems: "MAX" };
      if (args.depth >= 1) root.children = [row];
      if (args.depth >= 2) row.children = [{ id: "3:4", type: "TEXT", name: "Label",
        characters: "Nested", layoutSizingHorizontal: "FILL", layoutSizingVertical: "FILL" }];
      return res.end(JSON.stringify({ ...head, cacheHit: true, data: { document: root } }));
    }
    if (name === "design_tree") return res.end(JSON.stringify({ ...head, cacheHit: true,
      data: { document: { id: "1:2", type: "TEXT", name: "Label", characters: "fixture text" } } }));
    res.end(JSON.stringify({state:"ready",view:args.view,total:0,nextOffset:null}));
  });
  worker.listen(socket);
  await once(worker, "listening");
  writeFileSync(dir + "/token", "local-test-token\n");
  writeFileSync(dir + "/api-key", "fixture-key\n");
  const child = spawn(process.execPath, ["dist/index.js"], {
    env: { ...process.env, MCP_TRANSPORT: "http", MCP_SECRET_DIR: dir, SNAPSHOT_SOCKET: socket,
      FIGMA_API_KEY: "must-ignore-env", OUTPUT_FORMAT: "json" },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let logs = "";
  child.stderr.on("data", data => logs += data);
  child.stdout.on("data", data => logs += data);
  const clients = [];
  t.after(async () => {
    await Promise.all(clients.map(c => c.close()));
    if (child.exitCode === null && child.signalCode === null) {
      const exit = once(child, "exit");
      child.kill();
      await exit;
    }
    worker.closeAllConnections();
    worker.close();
    rmSync(dir, {recursive:true, force:true});
    assert.doesNotMatch(logs, /local-test-token|fixture-key|must-ignore-env/);
  });
  for (let i = 0; i < 100; i++) {
    assert.equal(child.exitCode, null, logs);
    try {
      const live = await fetch(base + "/live");
      assert.equal(live.status, 200);
      assert.deepEqual(await live.json(), {ok:true});
      break;
    } catch (err) {
      if (err.cause?.code !== "ECONNREFUSED" || i === 99) throw err;
      await sleep(50);
    }
  }
  for (const path of ["/mcp", "/compat"]) {
    assert.equal((await fetch(base + path, {method:"POST"})).status, 401);
    assert.equal((await send(path, "POST", {Authorization:"Bearer local-test-tokEn"})).status, 401);
    assert.equal((await send(path, "POST", {Authorization:[auth.Authorization, auth.Authorization]})).status, 401);
    assert.equal((await send(path, "GET")).status, 405);
    assert.equal((await send(path, "DELETE")).status, 405);
    assert.equal((await send(path, "POST", {Origin:"null"})).status, 403);
    assert.equal((await send(path, "POST", {Host:"example.invalid"})).status, 403);
  }
  assert.equal((await send("/live", "GET", {Origin:base})).status, 403);
  assert.equal((await send("/mcp/")).status, 404);
  assert.equal((await send("/mcp?token=value")).status, 404);
  assert.equal((await send("/mcp", "POST", {}, "x".repeat(65537))).status, 413);
  assert.equal((await send("/mcp", "POST", {}, "{")).status, 400);
  assert.equal((await send("/mcp", "POST", {Accept:"text/plain"})).status, 406);
  assert.equal((await send("/mcp", "POST", {"Content-Type":"text/plain"})).status, 415);
  assert.equal(calls.length, 0);
  async function connect(path) {
    const client = new Client({name:"fixture",version:"1"});
    clients.push(client);
    const transport = new StreamableHTTPClientTransport(new URL(base + path), {requestInit:{headers:auth}});
    await client.connect(transport);
    assert.equal(transport.sessionId, undefined);
    return client;
  }
  const [main, compat] = await Promise.all([connect("/mcp"), connect("/compat")]);
  const [primary, legacy] = await Promise.all([main.listTools(), compat.listTools()]);
  assert.equal(primary.tools.length, 12);
  assert.ok(primary.tools.some(t => t.name === "figma_export_node_images"));
  await assert.rejects(compat.callTool({name:"figma_export_node_images",arguments:{}}), /Unknown tool/);
  assert.ok(primary.tools.every(t => t.name !== "get_figma_data" && t.annotations.readOnlyHint));
  assert.deepEqual(legacy.tools.map(t => t.name), ["get_figma_data"]);
  const skillName = "figma-diff-review";
  const prefix = "skill://figma-review/" + skillName + "/";
  const uri = prefix + "SKILL.md";
  async function rpc(method, params = {}, path = "/mcp") {
    const response = await send(path, "POST", {}, JSON.stringify({jsonrpc:"2.0", id:1, method, params}));
    assert.equal(response.status, 200);
    return JSON.parse(response.text);
  }
  const init = await rpc("initialize", {protocolVersion:"2025-03-26", capabilities:{},
    clientInfo:{name:"test",version:"1"}});
  assert.deepEqual(init.result.capabilities.extensions, {"io.modelcontextprotocol/skills":{}});
  assert.match(init.result.instructions, /figma_get_skill_guide/);
  const {skills} = (await rpc("skills/list")).result;
  assert.deepEqual(skills.map(s => s.uri), [uri]);
  const [manifest] = skills;
  assert.deepEqual(Object.keys(manifest).sort(), ["frontmatter", "resources", "uri"]);
  assert.equal(manifest.frontmatter.name, skillName);
  assert.ok(manifest.frontmatter.description.trim());
  assert.equal(manifest.uri, prefix + "SKILL.md");
  assert.ok(manifest.resources.reduce((n, r) => n + r.size, 0) <= 16 * 1024 * 1024);
  assert.deepEqual((await rpc("skills/get", {uri})).result.skill, skills[0]);
  assert.equal((await rpc("skills/get", {uri:uri+"?"})).error.code, -32002);
  assert.equal((await rpc("skills/list", {cursor:"bad"})).error.code, -32602);
  assert.equal((await rpc("skills/list", {}, "/compat")).error.code, -32601);
  assert.equal((await rpc("resources/read", {uri}, "/compat")).error.code, -32601);
  const guide = (args={}) => main.callTool({name:"figma_get_skill_guide", arguments:args});
  const {resources} = (await rpc("resources/list")).result;
  assert.deepEqual(manifest.resources, resources.map(({uri, digest, size}) => ({uri, digest, size})));
  assert.equal(new Set(manifest.resources.map(r => r.uri)).size, 2);
  assert.deepEqual(resources.map(r => r.name), ["SKILL.md", "checklist.py"]);
  const retired = "skill://figma-review/ok-figma-ui-fidelity-delivery/SKILL.md";
  assert.equal((await rpc("skills/get", {uri:retired})).error.code, -32002);
  await assert.rejects(main.readResource({uri:retired}), /Unknown skill resource/);
  await assert.rejects(guide({file:"scripts/diff_ledger.py"}), /Invalid skill/);
  for (const r of resources) {
    const file = r.name;
    const relative = skillName + "/" + file;
    const expected = readFileSync(new URL("./SKILLS/" + relative, import.meta.url), "utf8");
    assert.equal(r.uri, prefix + file);
    assert.equal(r.size, Buffer.byteLength(expected));
    assert.equal(r.digest, "sha256:" + createHash("sha256").update(expected).digest("hex"));
    assert.equal((await main.readResource({uri:r.uri})).contents[0].text, expected);
    assert.equal((await guide({skill:skillName, file})).content[0].text, expected);
    if (file === "SKILL.md") assert.equal((await guide()).content[0].text, expected);
  }
  for (const args of [{skill:"bad"}, {file:"../token"}, {file:"__proto__"}, {url:"x"}])
    await assert.rejects(guide(args), /Invalid skill/);
  await assert.rejects(compat.callTool({name:"figma_get_skill_guide",arguments:{}}), /Unknown tool/);
  await assert.rejects(main.readResource({uri:prefix + "../token"}), /Unknown skill resource/);
  const compare = { name:"figma_compare_result", arguments:{fileKey:"demo",fromVersion:"1",
    toVersion:"2",view:"compact",groupBy:"module"} };
  const design = { name:"get_figma_data", arguments:{fileKey:"demo",nodeId:"1-2"} };
  await assert.rejects(main.callTool(design), /Unknown tool/);
  await assert.rejects(compat.callTool(compare), /Unknown tool/);
  assert.equal(calls.length, 0);
  const [a,b] = await Promise.all([main.callTool(compare), compat.callTool(design)]);
  assert.equal(JSON.parse(a.content[0].text).view, "compact");
  assert.match(b.content[0].text, /fixture text/);
  assert.deepEqual(calls.map(c => c[0]).sort(), ["design_head","design_tree","figma_compare_result"]);
  assert.ok(calls.every(c => c[2] === "fixture-key"));
  assert.deepEqual(calls.find(c => c[0] === compare.name)[1], compare.arguments);

  for (const depth of [1, 0, 2]) {
    const result = await compat.callTool({ ...design, arguments: { ...design.arguments, depth } });
    assert.ok(!result.isError, result.content[0].text);
    const { nodes: [root], globalVars } = JSON.parse(result.content[0].text);
    assert.equal(root.name, "Root");
    if (depth === 0) {
      assert.equal(root.children, undefined);
      continue;
    }
    const [row] = root.children;
    const layout = globalVars.styles[row.layout];
    assert.equal(layout.justifyContent, depth === 1 ? "center" : "stretch");
    assert.equal(layout.alignItems, depth === 1 ? "flex-end" : "stretch");
    if (depth === 1) assert.equal(row.children, undefined);
    else assert.equal(row.children[0].text, "Nested");
  }
});

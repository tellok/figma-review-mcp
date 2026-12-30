import fs from "node:fs";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
const base = "http://127.0.0.1:18283";
for (let i = 0; i < 100; i++) {
  if (await fetch(base + "/live").then(r => r.ok, () => false)) break;
  await new Promise(resolve => setTimeout(resolve, 200));
}
const token = fs.readFileSync("/run/figma/token", "utf8").trim();
const client = new Client({ name: "bench", version: "1" });
await client.connect(new StreamableHTTPClientTransport(new URL(base + "/mcp"), {
  requestInit: { headers: { Authorization: "Bearer " + token } },
}));
const args = {
  fileKey: process.env.FILE,
  fromVersion: process.env.BASE,
  toVersion: process.env.HEAD,
};
const run = async (name) => {
  const result = await client.callTool({ name: "figma_" + name, arguments: args });
  if (result.isError) throw Error("Benchmark tool failed: " + name);
  return JSON.parse(result.content[0].text);
};
let t = performance.now(),
  r = await run("compare_versions"),
  state = "";
while (!r.complete) {
  if (state !== r.state) console.log(performance.now() - t, (state = r.state));
  if (
    ![
      "queued",
      "downloading",
      "indexing",
      "comparing",
      "building",
      "download",
      "index",
    ].includes(state)
  )
    throw Error(JSON.stringify(r));
  await new Promise((resolve) => setTimeout(resolve, 250));
  r = await run("compare_result");
}
console.log("cold_ms", performance.now() - t);
fs.writeFileSync("/cache/result.json", JSON.stringify(r));
const hot = [];
for (let i = 0; i < 20; i++) {
  t = performance.now();
  if (JSON.stringify(await run("compare_versions")) !== JSON.stringify(r))
    throw Error("changed");
  hot.push(performance.now() - t);
}
console.log(
  "hot_ms",
  hot.sort((a, b) => a - b)[10],
);
await client.close();

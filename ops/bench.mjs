import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import fs from "node:fs";
const child = spawn("node", ["dist/index.js"], {
  stdio: ["pipe", "pipe", "inherit"],
});
const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
let id = 0;
async function send(method, params) {
  child.stdin.write(
    JSON.stringify({ jsonrpc: "2.0", method, params, id: ++id }) + "\n",
  );
  const r = JSON.parse((await lines.next()).value);
  if (r.error || r.result.isError) throw Error(JSON.stringify(r).slice(0, 240));
  return r.result;
}
await send("initialize", {
  protocolVersion: "2025-03-26",
  capabilities: {},
  clientInfo: { name: "bench", version: "1" },
});
child.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n');
const args = {
  fileKey: process.env.FILE,
  fromVersion: process.env.BASE,
  toVersion: process.env.HEAD,
};
const run = async (name) =>
  JSON.parse(
    (await send("tools/call", { name: "figma_" + name, arguments: args }))
      .content[0].text,
  );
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
fs.writeFileSync("/ipc/result.json", JSON.stringify(r));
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
  "client",
  fs
    .readFileSync("/proc/" + child.pid + "/status", "utf8")
    .match(/VmHWM:.*/)[0],
);
child.stdin.end();

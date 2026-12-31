#!/usr/bin/env bash
# Offline acceptance of the exact combined image. Synthetic credentials only.
set -euo pipefail
image=${1:?image required}
arch=${2:-amd64}
tmp=$(mktemp -d)
cid=
cleanup() {
  if [[ -n "$cid" ]]; then
    docker logs "$cid" >&2 || true
    docker rm -fv "$cid" >/dev/null || true
  fi
  rm -rf "$tmp"
}
trap cleanup EXIT
mkdir "$tmp/keys"
printf 'fixture\n' > "$tmp/keys/api-key"
printf 'test-only\n' > "$tmp/keys/token"
chmod 755 "$tmp/keys"
chmod 444 "$tmp/keys/"*
run=(docker run --platform "linux/$arch" --network none --read-only --cap-drop ALL
     --security-opt no-new-privileges --pids-limit 48
     --tmpfs /ipc:rw,nosuid,nodev,noexec,mode=0700,uid=1000,gid=1000
     --tmpfs /tmp:rw,nosuid,nodev,noexec)
"${run[@]}" --rm "$image" python -c 'import service; assert service.scheduler'
echo '{"version":"1","document":{"id":"0","type":"DOCUMENT","children":[]}}' |
  "${run[@]}" --rm -i "$image" /app/figscan | tail -1 | jq -e '.version=="1"'
echo '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' |
  "${run[@]}" --rm -i --tmpfs /cache:rw,noexec,nosuid,nodev,uid=1000,gid=1000,mode=0700 -e FIGMA_API_KEY=fixture "$image" |
  jq -se 'length==1 and (.[0].result.tools | length==13 and any(.[]; .name=="get_figma_data") and any(.[]; .name=="figma_get_skill_guide"))'

# Supply only the shallow upstream replies in this offline HTTP fixture. The
# image, worker environment and earlier unmodified-image checks stay intact.
purelib=$("${run[@]}" --rm "$image" python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
cat > "$tmp/sitecustomize.py" <<'PY'
import io, json, urllib.parse, urllib.request

def shallow(self, req, *args, **kwargs):
    url = urllib.parse.urlsplit(req.full_url)
    params = urllib.parse.parse_qs(url.query, strict_parsing=True, keep_blank_values=True)
    version = params.get("version", [""])[0]
    allowed = (req.get_method() == "GET" and req.get_header("X-figma-token") == "fixture"
               and req.get_header("Cache-control") == "no-cache"
               and (url.scheme, url.netloc, url.path, url.fragment) ==
                   ("https", "api.figma.com", "/v1/files/demo", "")
               and version in ("1", "2") and params == {"depth": ["1"], "version": [version]})
    with open("/tmp/probes", "a") as log:
        print(version if allowed else "unexpected", file=log)
    if not allowed:
        raise AssertionError("unexpected upstream request")
    return io.BytesIO(json.dumps(dict(version=version, lastModified="2026-01-01T00:00:00Z")).encode())

urllib.request.OpenerDirector.open = shallow
PY
chmod 444 "$tmp/sitecustomize.py"
cid=$("${run[@]}" -d -v /cache -v "$tmp/keys:/run/figma:ro" \
    -v "$tmp/sitecustomize.py:$purelib/sitecustomize.py:ro" -e MCP_TRANSPORT=http "$image")
probe() {
  docker exec -i "$cid" python - "$1" <<'PY'
import hashlib, http.client, json, os, stat, sys, time
from pathlib import Path
import engine, service

for _ in range(150):
    conn = http.client.HTTPConnection("127.0.0.1", 18283, timeout=4)
    try:
        conn.request("GET", "/live")
        assert conn.getresponse().status == 200
        break
    except ConnectionRefusedError:
        time.sleep(.2)
else:
    raise RuntimeError("HTTP startup timeout")
assert os.getuid() != 0
assert service.SOCKET.is_socket() and not stat.S_IMODE(service.SOCKET.stat().st_mode) & 0o077

def rpc(path, method, params):
    conn = http.client.HTTPConnection("127.0.0.1", 18283, timeout=15)
    conn.request("POST", path, json.dumps(dict(jsonrpc="2.0", method=method, params=params, id=1)),
                 {"Authorization":"Bearer test-only", "Content-Type":"application/json",
                  "Accept":"application/json, text/event-stream"})
    response = conn.getresponse()
    assert response.status == 200
    return json.load(response)["result"]

expected = set("""
figma_get_file figma_get_file_nodes figma_get_file_versions figma_get_comments
figma_prepare_snapshot figma_get_snapshot_info figma_compare_versions figma_compare_result
figma_read_nodes figma_download_snapshot figma_get_skill_guide figma_export_node_images
""".split())
tools = rpc("/mcp", "tools/list", {})["tools"]
assert len(tools) == len(expected) and {t["name"] for t in tools} == expected
name = "figma-diff-review"
uri = "skill://figma-review/" + name + "/SKILL.md"
skill, = rpc("/mcp", "skills/list", {})["skills"]
assert skill["uri"] == uri and rpc("/mcp", "skills/get", {"uri":uri})["skill"] == skill
resources = rpc("/mcp", "resources/list", {})["resources"]
assert set(skill) == {"uri", "frontmatter", "resources"}
assert skill["frontmatter"]["name"] == name and skill["frontmatter"]["description"]
assert len(resources) == len(skill["resources"]) == 2
assert {r["name"] for r in resources} == {"SKILL.md", "checklist.py"}
from pathlib import Path
root = Path("/app/SKILLS")
assert not Path("/app/.agents/skills").exists()
assert {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()} == {
    name + "/SKILL.md", name + "/checklist.py"
}
assert sum(r["size"] for r in resources) <= 16 * 1024 * 1024
def guide(args):
    return rpc("/mcp","tools/call",dict(name="figma_get_skill_guide",arguments=args))["content"][0]["text"]
assert name in guide({})
for r, entry in zip(resources, skill["resources"]):
    assert r["uri"] == uri.removesuffix("SKILL.md") + r["name"]
    assert entry == {key:r[key] for key in ("uri","digest","size")}
    text = rpc("/mcp", "resources/read", {"uri":r["uri"]})["contents"][0]["text"]
    assert text and text == guide(dict(skill=name,file=r["name"]))
    assert len(text.encode()) == r["size"]
    assert r["digest"] == "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    if r["name"].endswith(".py"):
        compile(text, r["name"], "exec")

assert [t["name"] for t in rpc("/compat", "tools/list", {})["tools"]] == ["get_figma_data"]
root = service.ROOT / service._ns_name(service._token_digest("fixture"), "demo", False)
if sys.argv[1] == "first":
    root.mkdir()
    for version in ("1", "2"):
        path = root / version
        path.mkdir()
        raw = engine.encode(dict(version=version, lastModified="2026-01-01T00:00:00Z",
            document=dict(id="0:0", name="D", type="DOCUMENT",
            children=[dict(id="1:1", type="TEXT", name="T", characters=version)])))
        (path/"file.json").write_bytes(raw)
        info = engine.build_index(path,version)
        info.update(geometry=False, bytes=len(raw), sha256=engine.digest(raw))
        (path/"info.json").write_bytes(engine.encode(info))
    assert (root/"2"/"delta.db").exists()
    engine._figscan.close()

args = dict(fileKey="demo", fromVersion="1", toVersion="2",view="compact")
name = "figma_compare_versions" if sys.argv[1] == "first" else "figma_compare_result"
for attempt in range(1, 101):
    result = rpc("/mcp", "tools/call", dict(name=name, arguments=args))
    item = json.loads(result["content"][0]["text"])
    if item["state"] == "ready":
        assert item["total"] == 1 and item["changes"][0]["id"] == "1:1"
        assert [s["lastModified"] for s in item["snapshots"]] == ["2026-01-01T00:00:00Z"] * 2
        probes = Path("/tmp/probes").read_text().splitlines()
        assert sorted(probes) == sorted(["1", "2"] * attempt), probes
        break
    assert item["state"] in ("queued","comparing")
    time.sleep(.1)
else:
    raise RuntimeError("worker unavailable")
if sys.argv[1] == "restart":
    workers = [p for p in Path("/proc").glob("[0-9]*/cmdline")
               if b"/app/service.py" in p.read_bytes().split(b"\0")]
    assert len(workers) == 1
    print(workers[0].parent.name)
PY
}
probe first
docker stop -t 35 "$cid" >/dev/null
test "$(docker wait "$cid")" = 0
docker start "$cid" >/dev/null
pid=$(probe restart)
[[ $pid =~ ^[0-9]+$ ]]
# PID 1 can terminate the exec session immediately after the signal.
docker exec "$cid" sh -c 'kill -9 "$1"' sh "$pid" || test "$(docker inspect -f '{{.State.Running}}' "$cid")" = false
for i in {1..30}; do
  [[ $(docker inspect -f '{{.State.Running}}' "$cid") == false ]] && break
  sleep 1
done
test "$(docker inspect -f '{{.State.ExitCode}}' "$cid")" = 1
docker logs "$cid" 2>&1 | grep 'Snapshot worker exited unexpectedly.*SIGKILL'
if [[ $arch == amd64 ]]; then
  cp snapshot/test_engine.py "$tmp/test_engine.py"
  chmod 444 "$tmp/test_engine.py"
  # The scanner requires 3 GiB free before a download. Docker's default tmpfs
  # size depends on the host. Give only the test fixtures a 4 GiB ceiling.
  "${run[@]}" --rm --init --tmpfs /cache:rw,noexec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=4g \
    -e TMPDIR=/cache -v "$tmp/test_engine.py:/app/test_engine.py:ro" "$image" \
    python -m unittest -v test_engine 2>&1 | tee "$tmp/tests.log"
  grep -Eq '^Ran [1-9][0-9]* tests' "$tmp/tests.log"
  grep -Fx OK "$tmp/tests.log"
fi

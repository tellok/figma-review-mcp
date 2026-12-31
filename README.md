# Figma Review MCP

Standalone read-only MCP server using the official TypeScript MCP SDK and the [Figma REST API](https://developers.figma.com/docs/rest-api/file-endpoints/). The adapter has no dependency on another Figma MCP server. It reuses Tellok's existing immutable snapshot, indexing, prewarming and comparison code.

## Run

Use Node 24. Run `npm ci && npm test` and set `FIGMA_API_KEY` for stdio. Only `figma_get_comments` and `figma_get_file_versions` read metadata directly. The three document readers require the matching resident worker and SNAPSHOT_SOCKET. If the socket or cache is unavailable they return an error without contacting Figma from the adapter.

The [deployment guide](snapshot/README.md#install) uses a single image containing Node, Python and the Go scanner. Node starts and supervises the worker. On an ARM64 Mac with Docker Desktop and jq, run `sh ops/build.sh` from the repository root to build and smoke-test it. Transfer one image with docker save/load. Keep the existing cache, registry and gateway allowlist for `figma-review`.

## Native Streamable HTTP

Set `MCP_TRANSPORT=http` to listen only on `127.0.0.1:18283`. Mount the bearer token at `/run/figma/token` and the Figma API key at `/run/figma/api-key` as read-only, single-line files. The service reads both at startup and ignores FIGMA_API_KEY in HTTP mode. For isolated tests, MCP_SECRET_DIR overrides the directory containing those two filenames. The default SNAPSHOT_SOCKET is `/ipc/snapshot.sock`. The same image serves both paths directly using the SDK and the shared business handlers.

| Path | Access | Result |
| --- | --- | --- |
| POST /mcp | Bearer | Twelve tools including figma_export_node_images and figma_get_skill_guide, plus native Skills and resources |
| POST /compat | Bearer | Only get_figma_data |
| GET /live | No bearer required | Process liveness only, no upstream request or credential check |

Use the exact Host header `127.0.0.1:18283` and omit Origin on every route. Both MCP routes require `Authorization: Bearer <token>`, `Content-Type: application/json` and `Accept: application/json, text/event-stream`. Requests are stateless, with JSON responses and a 64 KiB request limit. Standalone GET event streams and session deletion return 405. Both tools/list and tools/call enforce the path's catalog. Do not expose the listener on a public interface. A container client must share the adapter's loopback network namespace. The HTTP process never launches a stdio child.

Omit MCP_TRANSPORT or set it to `stdio` for the original single stdio catalog. That mode uses FIGMA_API_KEY, exposes snapshot tools when SNAPSHOT_SOCKET is set and opens no HTTP port.

## Export node images

Call `figma_export_node_images` on /mcp or stdio. It uses Figma REST directly and requires no browser or snapshot worker.

```json
{"fileKey":"Example","version":"9007199254740993","ids":["1:2","3:4"],"format":"PNG","scale":1,"use_absolute_bounds":false}
```

Use one ID, a comma-separated string or an array of up to 32 IDs. The tool normalizes URL-style IDs and returns one entry per distinct ID in request order. Each entry in `results` contains `id` and either a private HTTPS `url` (expires after 30 days) or an `error`. Keep signed URLs out of logs. Formats are PNG (default), JPG, SVG and PDF. Scale ranges from 0.01 to 4. Figma may downscale above 32 megapixels. Absolute bounds use the node dimensions. To crop an arbitrary rectangle, download the rendered image and crop locally.

Omit version for current content. For a historical render, pass an exact numeric string. The tool verifies the version and node membership via the nodes endpoint, then sends the same version to GET /v1/images/{fileKey}. It never retries against current content. Figma normally omits the render version in its response, so `requestedVersion` describes the request. For a node known to change visually, run `npm run build` and then `node scripts/check-image-versions.mjs FILE_KEY NODE_ID OLD_VERSION NEW_VERSION` with FIGMA_API_KEY set. The check downloads both PNGs without credentials and compares their hashes. Identical bytes are inconclusive.

## Bundled Figma Skill

The root-level `SKILLS/` directory contains the public Skills served by this MCP server. The image bundles only [figma-diff-review](SKILLS/figma-diff-review/SKILL.md) and its local SQLite checklist. Start with a module overview, scan compact rows, and fetch details for selected changes. Keep project-specific implementation and visual acceptance policies in your own workspace.

On /mcp and stdio, discover `io.modelcontextprotocol/skills` during initialization. Use `skills/list` then `skills/get` with the returned `uri`. Read each file using `resources/read` with its exact URI from `resources/list`. The main URI is `skill://figma-review/figma-diff-review/SKILL.md`. The server returns text and never executes a client script.

Each Skill manifest has `uri`, `frontmatter` (including `name` and `description`) and `resources`. Manifest entries contain only `uri`, `digest` and `size` in UTF-8 bytes. Use `resources/list` for display names and media types. Gateway clients should use the rewritten URIs returned during discovery.

To run the gateway regression locally, use the gateway revision and Go toolchain pinned in the Skills CI job. After `npm ci && npm run build`, run `bash tests/gateway/run.sh /path/to/mcp-gateway` with port 18283 free. The test uses two catalog names for the local HTTP fixture, exercises aggregate discovery, and verifies the files in both namespaces. It needs no live Figma credentials.

For tools-only clients, allow `figma_get_skill_guide` through the gateway and call it with `{}` for SKILL.md. The optional `skill` is `figma-diff-review`. Set `file` to one of the following relative names to read the same content.

- `SKILL.md`
- `checklist.py`

After upgrading, refresh discovery and replace cached Skill URIs and file paths. The old URI and nested file names are no longer served. The no-argument guide call still works. Run the optional checklist locally in a private directory. The workflow can be read remotely without installing a local Skill. Clients that rely on local auto-discovery still need a local installation. The compatibility route exposes only get_figma_data.

## get_figma_data

Map the gateway tool directly to `get_figma_data(fileKey, nodeId?, depth?)`. It returns one MCP text item with metadata, nodes and globalVars. YAML is the default. Set OUTPUT_FORMAT=json for indented JSON. Node IDs accept URL hyphens and instance paths. Positive depth counts edges from the document or selected node. Failures set isError and start with "Error fetching file:".

By default each design read checks access, version and lastModified through a shallow Figma request, including for pinned versions. Concurrent requests share probes and snapshot preparation. The worker isolates snapshots by credential, file, live or pinned mode, version, lastModified and geometry. A failed probe never falls back to an old snapshot. Live and pinned reads taking at least five seconds recheck their revision before returning the design.

The adapter accepts two optional environment settings.

* `FIGMA_HEAD_TTL_MS` defaults to 0. Set it to 1000 to reuse successful checks during bursts across adapter processes using the same worker. The maximum is 3000. During that interval edits or revoked access can go undetected. Leave this disabled for strict freshness. In `_meta`, `latest` denotes live request mode, `headCacheHit` flags reuse, `checkedAt` is the check time in Unix milliseconds and `headAgeMs` reports age at lookup. A revision mismatch forces a fresh probe.
* `FIGMA_READ_TIMEOUT_MS` defaults to 52000, capped at 55000. This budget covers probes, queuing, polling and recovery. The worker keeps running after the adapter stops waiting. A design call retries at most one transient socket failure or HTTP 502/503/504 without Retry-After on a read-only RPC. It never automatically replays job submission, HTTP 429, or a permission failure.

Check for `complete: false` and `retryable: true` in JSON text or `_meta` before processing a result. A `pending` or `unavailable` response contains no design data. Retry the original tool arguments after `retryAfter` seconds. Pending responses include the job ID and last observed stage when available. Successful results retain cacheHit, cacheSource, cacheReadMs, version, lastModified, latest, paths and truncated in `_meta`. The timer excludes the initial version check.

New revisions still download the entire response. The writer remembers up to 128 full checkpoints within the same credential, file, geometry and read mode. It hard-links immutable indexes, checks unchanged subtrees against the new bytes and writes a separate delta. It never chains deltas. After restart, eviction or extensive edits the next build may require a full index. Run `FIGSCAN=/path/to/figscan PYTHONPATH=snapshot python3 ops/design_bench.py` on Linux for an offline 180,019-node, 150 MB three-revision test. Pass 650 as the final argument for 129 MB. The fixture simulates download locally and reports separate process RSS high-water marks.

The simplified tool uses paths=false and limits traversal to 1,200 nodes, 64 levels and 512 KiB of formatted text. Large attributes, component dictionaries or subtrees can produce metadata.truncated. Retry with a specific nodeId from nodes or metadata.omittedNodeIds and a smaller depth. The omitted list is a sample. Scoped component metadata is limited to indexed references.

Upgrade the combined image as a unit. When version is omitted, both the shallow probe and the full file or projection request omit version. Explicit versions stay pinned throughout. Figma can report different modification times for those two views even at the same version ID. Live reads start with a separate cache. Matching prewarmed and older snapshots remain available for explicit versions. A changed or absent cached timestamp triggers preparation in a separate revision directory with its own job and index. Old snapshots, comparison databases and export tickets retain their original meaning and expire normally. Explicit snapshot and comparison tools still address version-only history. Design reads never use comparison results. A missing live timestamp fails closed. If a save races the download, the adapter probes again once and retries only if the observed revision changed. A mismatched body is never published.

## REST-compatible design tools

`figma_get_file` and `figma_get_file_nodes` keep their JSON responses, including hidden nodes and null entries for unknown node IDs. They accept decimal version strings and optional geometry=paths. Small complete files use cached raw JSON. Larger files and scoped reads use the index. Truncated REST results have top-level truncated and omittedNodeIds. Read individual subtrees with ids and depth. Split batches over 32 IDs.

File-level ids, plugin_data and branch_data=true require Figma-specific projections. The worker caches live and pinned responses separately in a separate 12 MiB in-memory LRU keyed by credential, file, endpoint, read mode, version, lastModified and query options. A projection above 6 MiB returns an explicit size error. Reduce the depth or ID batch. A shallow version probe above 2 MiB retries with a single-node probe and fails closed if that also exceeds the limit.

The extractor in src/compat is adapted from [Figma Context MCP v0.6.4](https://github.com/GLips/Figma-Context-MCP/tree/v0.6.4/src) under its included MIT license. Imports are relative, the truthiness helper is local, and the image downloader is excluded. The adapter runs no upstream server or telemetry.

## Review

Use decimal **strings** for versions. For current comparisons, use `toVersion: "latest"`. At offset zero, each latest call checks the newest saved version before looking in cache. On lookup failure no stale result is returned. Pin the resulting resolvedToVersion when polling or paging. Use the same arguments for every page except offset. Stop only at nextOffset null. Snapshot jobs run asynchronously. Check state, complete and retryAfter.

* `figma_compare_versions` and `figma_compare_result` track stable IDs across saved versions. Omit nodeIds for a full comparison. Use prepare_snapshot, get_snapshot_info, read_nodes and download_snapshot with the figma_ prefix for individual snapshots.
* Use `view="summary"` for totals over all changes. Poll while queued or summarizing. This derives a report from the verified comparison database.
* Use `view="export"` for the full ordered JSON Lines stream. On a trusted workstation with Python 3.11+ and SSH, run `python3 ops/export.py openwrt SHA256 changes.jsonl.gz` with the returned digest. Enter the private ticket at the hidden prompt within 15 minutes. The file contains private design metadata. Keep it outside Git. The worker streams a single verified download without paging through the model.
* Use `view="page"` for detail. Default 10 items, maximum 50, about 48 KB per response. `complete` describes the computation. Check `returned`, `total`, `truncated`, `hasMore` and `nextOffset` for response coverage.

Each new comparison, offset-zero poll and snapshot lookup verifies each requested version and its exact `lastModified` with Figma. A newer save under the same ID invalidates the affected side and dependent results for new comparisons. On `not_found`, submit the comparison or prepare the snapshot again. Tickets already issued continue to address the original bytes until expiry or worker restart.

Keep the file, credential, numeric versions, paths and scope fixed. Pass the returned `jobId` on polls, view changes and all subsequent pages. Start each view at offset 0. Once the first page is ready, both tools serve positive offsets in `page`, `compact` and `overview` from that exact result, even if a later save has already produced a new comparison. These pages make no Figma requests and do not recheck upstream access. Access can therefore persist for up to 15 minutes after the verified first page unless the worker learns of a denial sooner. Reading more pages never extends the window.

To check current permissions and revisions, start at offset 0 without `jobId`. Worker restart, expiry or eviction can also require this step. If you receive `comparison_revision_mismatch` or `pin_job_id_for_pagination`, discard the partial review and restart at offset 0 without `jobId`. Use the newly returned ID thereafter. Numeric pagination without a job ID remains available for unambiguous version pairs.

### Quick review of large comparisons

Both comparison tools support the following views. Start with `figma_compare_versions`, then use `figma_compare_result` for the same comparison. Preserve fileKey, numeric versions, paths and nodeIds. The first overview, grouped compact or detail request builds a small local SQLite index from the comparison, including for previously cached pairs. Poll the same view through `queued` and `indexing_changes` until ready. Ungrouped compact reads directly from the existing result without waiting for this index.

Example arguments for a synthetic comparison follow. Use a real file key and version pair when calling the tools.

```json
{"fileKey":"demo","fromVersion":"1","toVersion":"2","view":"overview","groupBy":"module","limit":50}
{"fileKey":"demo","fromVersion":"1","toVersion":"2","view":"compact","groupBy":"module","offset":0,"limit":50}
{"fileKey":"demo","fromVersion":"1","toVersion":"2","view":"detail","changeIds":["1:23","1:24"]}
```

* **overview** returns all affected groups in `groups` with id, name and count, sorted by descending count and then ID. No top-30 cutoff applies. Choose `groupBy` of `frame` (default, nearest FRAME including self), `page` (CANVAS) or `module` (outermost SECTION, otherwise outermost FRAME, otherwise page). Module boundaries are estimates. Each change counts once, on the new side for additions and edits and the old side for removals. A null ID covers ungrouped changes.
* **compact** returns `changes` in comparison order with id, short name, change, changed field names and categories such as 位置, 样式, 文案 and 结构. Renames include oldName. Added and removed nodes have empty fields. Specify groupBy to include groupId for local batching. No field values, paths or hashes are returned.
* **detail** requires 1–32 exact changed node IDs in `changeIds`. This selects rows within the original comparison. The independent `nodeIds` parameter changes the comparison scope. Results preserve first-requested order, deduplicate IDs and report missingChangeIds. Each row contains the original before/after summaries and modified field pairs in old/new order. Absent sides are null. The comparison stores previews and hashes for large values. Read pinned file nodes for raw values.
* In all three views `totalChanges` is the comparison-wide change count within `scope`, and `coverage` counts old and new nodes examined. `total` counts groups, changes or matched IDs for the selected view. `returned` counts this page only. Use the returned `nextOffset` until null, keeping view and selection fixed. The default limit is 10 and maximum 50. A page may stop early to stay within approximately 48 KB. A single oversized row is shortened with `rowTruncated: true` so paging can advance. Use export to recover the original comparison row.

A diff excludes unchanged triggers. The optional [repository review workflow](SKILLS/figma-diff-review/SKILL.md) uses a private local checklist to resume imports, reconcile group counts and record checks of related screens and entry points across sessions.

## Benchmark

Set BENCH_ROOT to a private writable directory and FIGMA_SECRETS_DIR to an absolute directory containing the two HTTP credentials. As a non-root user, run `sh ops/bench.sh IMAGE FILE_KEY FROM_VERSION TO_VERSION < ops/bench.mjs`. A disposable container serves native HTTP on its private loopback. The harness records the cold request, 20 warm reads and Node memory use. Compare data/result.json across runs. Keep private fixtures out of Git.

For a repeatable CPU test, mount the immutable snapshot cache read-only at /cache, an empty writable directory at /bench and ops/measure.py at /app/measure.py in a network-disabled container. Set SQLITE_TMPDIR=/bench and use the same two-CPU quota, 256 MiB limit, cached version directories and scope across runs. Run `python /app/measure.py BEFORE_DIR AFTER_DIR NODE_ID`. It times fresh indexing of the second raw file separately from comparison of the existing pinned indexes. CPU percentage includes child processes, with 100% representing one fully used core. Compare ordered row digests as well as counts. This excludes upstream download time.

### Performance Gate

Run `npm run test:perf` (or `python3 ops/perf_gate.py`, optionally passing `--ab-base <ref>` to override the default `HEAD~1` baseline). The single standard gate generates deterministic synthetic 54,611-node (~32 MiB) Figma snapshots without private fixtures, runs balanced ABBA interleaved rounds against the base commit on the same host, gates wall and CPU timings relative to that base (showing absolute ceilings in `ops/perf_budgets.json` as advisories, or enforcing them when a base median is unavailable), and always enforces peak RSS, disk footprint, FD delta, `PRAGMA integrity_check`, bit-for-bit SHA-256 comparison digests, concurrent pagination, format sensitivity, and legacy cache upgrade checks. GitHub Actions runs this gate via `.github/workflows/ci.yml`.

## Adaptive warming in 1.2.0

The resident worker checks active files every five minutes and caches each active scope independently. Remove the old host timer and warming script. See the [worker guide](snapshot/README.md#resident-scheduling-in-120) for budgets, verification, cache compatibility and rollback.

## Release workflow

The private npm project produces one multi-platform container image. CI does not publish to npm or deploy the service.

1. Use Node 24 and npm ci. Add a Changeset with `npx --no-install changeset` on the feature branch. Submit the markdown file with the feature PR. Leave versions, CHANGELOG and .changeset/release.json to the version workflow.
2. On main the Version PR workflow detects pending files before installation. Changesets CLI 3.2.0 computes the bump. Store a repository-specific fine-grained PAT as VERSION_PR_TOKEN with Contents and Pull requests read/write for this repository. Only the maintenance component receives it. Missing credentials stop maintenance. After configuration rerun Version PR on main.
3. Review release/version-update. The PR contains the package and lock versions, server version, local image references, changelog and source record. Read-only checks install from the lock and reproduce the proposed tree. A changed base requires a refreshed PR. Forks use native GitHub approval policies. Supplemental target rechecks are limited to same-repository PRs. No optional check skips are configured.
4. Merge the approved version PR. Only a normal main push with a matching record, associated merged PR, original base, source marker and exact tree can release. Tag pushes do nothing. Formal tests and image acceptance use the original merge. Each architecture builds once for the combined image. Temporary Docker archives stay on the hosted runner. Verified platform tags are reused on retries. No shared persistent build cache is assumed.
5. The workflow assembles one revision-annotated OCI index, checks amd64 and arm64 digests, pulls each child and creates the Git tag and Release with the exact changelog section and a versioned JSON manifest. Use the pinned pull command from that Release. Authenticate to GHCR with read:packages if needed. Tag the image locally for pull_policy: never. Keep the previous image and matching cache backup for [rollback](snapshot/README.md#migration-and-rollback).

For recovery run Verified image release from main with the original version PR number and full 40-character merge SHA. The same gate rejects unrelated sources. A conflicting tag, manifest or attachment stops publication. Normal publication and recovery use the same stable channel. After release verification the serialized job compares published stable vMAJOR.MINOR.PATCH releases numerically, excluding prereleases, drafts and unpaired Git tags. Only the highest release may advance the GHCR :latest alias and GitHub Latest. The alias reuses the exact multi-platform digest. Unknown or newer live aliases block changes. The two writes are not atomic. Rerun the same recovery to repair a partial update. Pin digests for reproducible deployments. Rerun a failed job for transient failures. A missing local archive can be recreated from a verified platform image. Only the release job can write packages and releases. Avoid placing secrets in build inputs or design files in the repository.

The shared components were checked on 2026-12-24 against tellok/actions main at 9df224593aad286a012adc6760fa7de7cb175e22. The workflow follows the single-unit version PR pattern of tellok/futu-service-mcp at 5220be660853dd4942e57c493dd6a385fb4273ab.

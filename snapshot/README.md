# Disk-backed Figma version comparison

The review service queues one job at a time. For large comparisons two spawned readers use independent read-only SQLite connections and bounded batches. Candidate order is preserved. It downloads a pinned version from api.figma.com in 128 KiB blocks, decodes gzip incrementally, and saves each immutable response as file.json. A Go scanner reads that file with encoding/json/jsontext and streams compact rows to the Python SQLite writer. Each row retains the node ID, parent, preorder interval, name, type, child IDs in order, a SHA-256 digest and the offsets of the two byte ranges around the children array. It does not store a second copy of the node properties. Memory depends on the largest individual value, depth, child list and SQLite caches.

The scanner hashes each node's own fields plus its ordered child IDs. SQL matches nodes by stable ID and checks parent IDs for the version pair. For candidate modifications, the reader seeks to the two ranges, inserts the child IDs and compares normalized attributes. This ignores changes in wire formatting and object key order. Direct node reads use the same offsets. Legacy v4 rows are readable, but mixing old and new indexes requires additional normalization work. Never edit a cached raw file in place because it would invalidate offsets. Full snapshots never cross the MCP gateway during comparison.

## Install

Build on a machine of the target architecture, then transfer the images with docker save and docker load. From the repository root run

```sh
docker build -t local/figma-review-mcp:1.2.1 .
docker build -t local/figma-review-worker:1.2.1 snapshot
docker run --rm -v "$PWD/snapshot/test_engine.py:/app/test_engine.py:ro" local/figma-review-worker:1.2.1 python -m unittest test_engine
```

Place compose.yaml on a persistent, private data volume. Run these commands in its directory on the target.

```sh
mkdir -p data ipc
chmod 700 data ipc
docker compose up -d --no-build
```

Use a dedicated cache directory. Only the worker needs access to the data volume. Mount the absolute ipc directory read-only at /ipc in the MCP server container and set SNAPSHOT_SOCKET=/ipc/snapshot.sock and FIGMA_API_KEY. Both containers must use the same UID. The socket is trusted and carries the API token. Do not publish it or expose either container via a public HTTP port. Use a gateway tool allowlist and restrict callers to a single trust domain per credential. Cache access follows the credential namespace and does not recheck upstream permissions on every hit. Purge cached files if access is revoked.

The default worker has a two-CPU quota and a 256 MiB memory limit including reclaimable filesystem cache. Before downloading, the worker evicts least recently accessed cache groups across files until 3 GiB is free. It removes dependent comparison results with an evicted version and protects both requested versions, active streams and valid tickets. If space remains insufficient the download is declined. A single uncompressed snapshot is limited to 768 MiB. Idle versions and results expire after seven days. Failed or interrupted jobs can be resubmitted with the original arguments. Completed snapshots and results survive restarts. A cold comparison can take minutes. Upstream rate limits apply.

## Tools

* figma_compare_versions takes fileKey, fromVersion and toVersion as strings. Use a decimal fromVersion and toVersion="latest" for current changes. The MCP adapter checks Figma version history live before cache access, returning resolvedToVersion, resolvedCreatedAt and checkedAt. A failed check returns an error without cached changes. Only saved versions are covered. Numeric endpoints still select a fixed historical pair. Optional nodeIds selects up to 32 subtree roots. Omit it for the whole document. Set paths=true to request vector geometry. This creates a separate cache.
* Poll figma_compare_result every 20–30 seconds with the same scope and fromVersion. For latest, pin the returned numeric resolvedToVersion as toVersion for polling and all pages. Passing latest again triggers a fresh check and a nonzero offset requires a numeric target. Retry the submission after busy or not_found. Respect retryAfter on HTTP 429. A jobId alone cannot fetch results. Require state=ready and complete=true. Check both snapshots and coverage counts, then pass nextOffset as offset until null. Limit defaults to 10, maximum 50.
* figma_prepare_snapshot takes fileKey and version, with optional paths. Repeat to poll or use figma_get_snapshot_info for a cached version.
* figma_read_nodes uses those arguments plus nodeIds. Large values are summarized. Use smaller batches on reduce_batch.
* figma_download_snapshot issues a bearer ticket for a cached version for 900 seconds. Never log or share it. Stream GET /snapshot with the Authorization Bearer header over the private Unix socket. Remote callers can use an authenticated SSH stream or repeat the MCP call with ticket and offset to read 48 KiB base64 chunks until eof. Verify byte count and SHA-256. The ticket expires on worker restart.

The comparison covers the document tree returned by the REST API, including hidden nodes and child ordering. It excludes file metadata, external library definitions and comments. Changes are net changes between snapshots. A parent order change and a child insertion can both appear. Group related rows when reporting. Large field values have previews and digests. Optional paths can be expensive. With snapshot mode enabled, legacy get-file and get-file-nodes responses above 6 MiB are rejected.

## Summary and export

Keep the same versions, paths and nodeIds when switching views. Scope is part of the cache key. Pagination and view are independent of the job ID. A summary counts every row once per dimension using the new path, or the old path for removals. The nearest frame and nearest component, component set or instance include the node itself. Groups are keyed by node ID and name, with a null bucket for unassigned rows. Each list displays the top 30 with group count, remainingChanges and truncation. Totals cover the entire comparison. The first report pass also writes a gzip JSONL export. Each line is a stored change with the same bounded property summaries as a page. No raw design snapshots are included.

Use the private socket download described in the project README or read base64 chunks via figma_download_snapshot with the export ticket and byte offset. Validate the compressed SHA256 and line count. The cache stores report and export alongside the comparison. Keep tickets and file contents out of logs. Timings are milliseconds for newly computed jobs. Older cached jobs may lack timings. Worker logs include stage, duration, cache status and error class.

## Resident scheduling in 1.2.0

Run one worker per cache. Scheduling starts automatically. Set FIGMA_PREWARM=0 on the worker and restart it to disable background checks. Remove the old host cron entry and figma-warm.sh. No file keys, page IDs, additional token files or exposed ports are needed.

The first client request after a restart teaches the worker which credential, file and geometry namespace to follow. Tokens and demand history stay in memory. A five-minute timer checks the latest 30 saved versions for up to four active namespaces. Real REST reads, snapshot requests and comparison submissions contribute to ranking. Polls, pagination and warming do not increase demand. Scores halve hourly and expire after 24 hours. The worker retains up to 64 namespaces and 64 scopes per namespace. Reading version history or resolving latest can signal a new head early. Duplicate head signals are coalesced. There is no public webhook listener.

The worker warms the newest pair, then the last earlier Shanghai calendar day against the newest when available. It checks the whole document and up to six individual scopes per namespace. Once indexes exist, nested reads also identify their containing pages on both sides. Missing entries are queued within budget. Existing results are checked without extending their lifetime. No new snapshot or comparison is required on an unchanged hit. Results may be rebuilt after eviction.

One queue writer, two CPUs, 256 MiB, a 3 GiB free-space gate, up to 16 background submissions and eight background API calls including downloads per five-minute window bound work. Two queue slots are reserved for client submissions. A 429 pauses background work for that credential for Retry-After (seconds or HTTP date, default one hour). Foreground latest checks remain live. Backoff and demand reset on restart. Check worker logs for warm check timer or hint, calls and jobs. After a real read, verify an unchanged timer cycle queues zero jobs once the cache is complete. Poll a pinned pair with one page ID at a time and verify cacheHit, scope and coverage.

## Index and comparison behavior

Each uncached version still needs a full upstream download and streaming scan. Compare downloadMs and indexMs separately. Within a credential, file and geometry namespace, a hard-linked immutable checkpoint (`index.db` + compact binary sidecar `index.idx`, `indexFormat: 2`, magic `FGIDX002`) supplies unchanged properties by stable node ID. Byte-identical subtrees are skipped directly against the checkpoint `file.json`; when only wire formatting changes (extra whitespace, newlines, indentation, or reordered object keys), whitespace- and key-order-independent 128-bit digests reuse unchanged nodes via a compact `offsets` table without forcing a full rebuild. Sparse edits use byte shifts, structural edits use coalesced `spans` (`FGDLT002`). Removed IDs are absent, moved IDs reuse matching payloads, and ordered child IDs detect reordering. Check `indexMode`, `indexFormat`, and `reusedNodes`. Large payload patches, unsupported links or incompatible checkpoints fall back to full indexes. No delta chains are created.

The first scoped request can compute the entire version pair. Later scopes filter the ordered result by node ID and both ancestor paths, including removals and moves across scope boundaries. Overlapping selections include a row once. `pairCacheHit` and `filteredFromPair` describe the initial build. `compareMs` covers the local pass and `jobMs` includes dependency work. Old scoped entries keep their original ordering until eviction.

## Migration and rollback

Before switching, retain both old images, configuration, allowlist and a private, consistent pre-upgrade cache backup. Keep the cache and Unix socket mounts. Start the new worker and adapter together. Verify ten tools including six snapshot tools and no rendering tools. No manual cache wipe or re-download from Figma is required: legacy caches (`index.db` without `FGIDX002`/`FGDLT002` sidecars or incomplete migrations) are detected automatically and upgraded locally from their existing `file.json` — on demand when selected as an incremental base or comparison endpoint, and progressively in bounded idle sweeps (up to 2 directories per sweep, full checkpoints before deltas, respecting the 3 GiB disk reserve and yielding to foreground MCP requests). Upgrades are deduplicated per directory, stage the complete index set into a fresh generation directory (`.idxgen.*`), flush and validate every file, and commit the entire index set atomically via a single `os.replace` of the `index.gen` pointer before best-effort hard-link mirroring to the top level. Both Python readers (`connect`) and the Go scanner (`OpenVersionViewCached`) resolve `index.gen` with generation-stability checks so concurrent readers always observe one consistent generation, and any failure (`ENOSPC`, `EIO`, permission error, or `SIGKILL`) leaves the original legacy cache immediately readable without requiring a retry. Leftover `.idxgen.*`, `.index.gen.tmp.*`, `.mirror.*`, and `.upgrade.tmp.*` entries are automatically cleaned on restart, reclaim, and subsequent upgrades. Set `FIGMA_AUTO_MIGRATE=0` to opt out of automatic upgrades. Never run both old and new workers on the same cache simultaneously. For rollback stop the new worker, restore the old images and configuration and use the pre-upgrade backup or a fresh cache. Older workers cannot interpret structural `spans`, `offsets`, or `index.gen` pointers. Leave external warming disabled. Never include cache contents, tickets, credentials or recovery copies in a release.

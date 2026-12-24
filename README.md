# Figma Review MCP

Standalone read-only MCP server using the official TypeScript MCP SDK and the [Figma REST API](https://developers.figma.com/docs/rest-api/file-endpoints/). The adapter has no dependency on another Figma MCP server. It reuses Tellok's existing immutable snapshot, indexing, prewarming and comparison code.

## Run

Use Node 20 or newer. Run `npm ci && npm test` and set `FIGMA_API_KEY` for stdio. The four standalone tools are `figma_get_comments`, `figma_get_file_versions`, `figma_get_file` and `figma_get_file_nodes`. The last two accept a pinned version. Direct reads have a 6 MiB limit.

For all ten tools, follow the [worker guide](snapshot/README.md). On an ARM64 Mac with Go and Docker Desktop, `sh ops/build.sh` checks the builder, builds both images and runs the worker tests. Transfer images with docker save/load. Never build on the gateway host. Keep the existing cache directory and private IPC mount. Retain the previous images, compose file, registry and tool allowlist for rollback. Use the gateway name `figma-review`. The worker reuses existing indexes, result IDs and cache namespaces.

## Review

Use decimal **strings** for versions. For current comparisons, use `toVersion: "latest"`. Every latest call checks the newest saved version before looking in cache. On lookup failure no stale result is returned. Pin the resulting resolvedToVersion when polling or paging. Use the same arguments for every page except offset. Stop only at nextOffset null. Snapshot jobs run asynchronously. Check state, complete and retryAfter.

* `figma_compare_versions` and `figma_compare_result` track stable IDs across saved versions. Omit nodeIds for a full comparison. Use prepare_snapshot, get_snapshot_info, read_nodes and download_snapshot with the figma_ prefix for individual snapshots.
* Use `view="summary"` for totals over all changes. Poll while queued or summarizing. This derives a report from the existing result database, including results created before 1.1.0.
* Use `view="export"` for the full ordered JSON Lines stream. On a trusted workstation with Python 3.11+ and SSH, run `python3 ops/export.py openwrt SHA256 changes.jsonl.gz` with the returned digest. Enter the private ticket at the hidden prompt within 15 minutes. The file contains private design metadata. Keep it outside Git. The worker streams a single verified download without paging through the model.
* Use `view="page"` for detail. Default 10 items, maximum 50, about 48 KB per response. `complete` describes the computation. Check `returned`, `total`, `truncated`, `hasMore` and `nextOffset` for response coverage.

## Benchmark

Use a dedicated empty cache for each run. The OP-specific harness reads a credential from the existing gateway secret store. Pass worker image, adapter image, file key and two pinned versions to ops/bench.sh with ops/bench.mjs on standard input. It records end-to-end processing, 20 warm reads and separate process high-water marks. Compare result.json from both IPC directories before switching the gateway. Keep private fixtures out of git.

For a repeatable CPU test, mount the immutable snapshot cache read-only at /cache, an empty writable directory at /bench and ops/measure.py at /app/measure.py in a network-disabled worker container. Set SQLITE_TMPDIR=/bench and use the same two-CPU quota, 256 MiB limit, cached version directories and scope on both images. Run `python /app/measure.py BEFORE_DIR AFTER_DIR NODE_ID`. It times fresh indexing of the second raw file separately from comparison of the existing pinned indexes. CPU percentage includes child processes, with 100% representing one fully used core. Compare ordered row digests as well as counts. This excludes upstream download time.

## Adaptive warming in 1.2.0

The resident worker checks active files every five minutes and caches each active scope independently. Remove the old host timer and warming script. See the [worker guide](snapshot/README.md#resident-scheduling-in-120) for budgets, verification, cache compatibility and rollback.

## Publishing a patch

Update the package, lockfile, server version, compose and local build examples together. Push the tested commit to main, then push a new annotated tag matching the package version, e.g. `git tag -a v1.2.1 -m "Release 1.2.1" && git push origin refs/tags/v1.2.1`. Never move a published tag.

[Release](.github/workflows/release.yml) runs the adapter and containerized worker tests before publishing to GHCR. The adapter ships pure JS and the worker cross-compiles the Go scanner. Both images use explicit file allowlists. Keep native dependencies out of the adapter unless the build switches to target-specific installation. The workflow uses only the job token, grants package write to the build job and contents write to the release job, and leaves package visibility unchanged. Existing packages must grant Actions access to this repository.

Each image uses the exact Git tag. The workflow checks the index and pulls both linux/amd64 and linux/arm64, verifying the platform and commit label before publishing release notes. Re-run failed jobs from Actions for transient failures. A retry verifies any existing versioned image instead of replacing it. A conflicting digest or revision requires investigation and a new patch tag. The release contains immutable pull commands. For a private package, authenticate with a credential authorized for read:packages via docker login --password-stdin. Never store it in the repository or image.

```sh
docker pull --platform linux/arm64 ghcr.io/tellok/figma-review-mcp:v1.2.1
docker pull --platform linux/arm64 ghcr.io/tellok/figma-review-worker:v1.2.1
```

Use the release digests for deployment and retain the previous pair for rollback. See the [worker migration guide](snapshot/README.md#migration-and-rollback). Local compose examples use local image names. Override those names with the pulled GHCR references or retag locally before starting with pull_policy: never.

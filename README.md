# Figma Review MCP

Standalone read-only MCP server using the official TypeScript MCP SDK and the [Figma REST API](https://developers.figma.com/docs/rest-api/file-endpoints/). The adapter has no dependency on another Figma MCP server. It reuses Tellok's existing immutable snapshot, indexing, prewarming and comparison code.

## Run

Use Node 20 or newer. Run `npm ci && npm test` and set `FIGMA_API_KEY` for stdio. The four standalone tools are `figma_get_comments`, `figma_get_file_versions`, `figma_get_file` and `figma_get_file_nodes`. The last two accept a pinned version. Direct reads have a 6 MiB limit.

For all twelve tools, follow the [worker guide](snapshot/README.md). On an ARM64 Mac with Go and Docker Desktop, `sh ops/build.sh` checks the builder, builds both images and runs the worker tests. Transfer images with docker save/load. Never build on the gateway host. Keep the existing cache directory and private IPC mount. Retain the previous images, compose file, registry and tool allowlist for rollback. Use the gateway name `figma-review`. The worker reuses existing indexes, result IDs and cache namespaces.

## Review

Use decimal **strings** for versions. For current comparisons, use `toVersion: "latest"`. Every latest call checks the newest saved version before looking in cache. On lookup failure no stale result is returned. Pin the resulting resolvedToVersion when polling or paging. Use the same arguments for every page except offset. Stop only at nextOffset null. Snapshot jobs run asynchronously. Check state, complete and retryAfter.

* `figma_compare_versions` and `figma_compare_result` track stable IDs across saved versions. Omit nodeIds for a full comparison. Use prepare_snapshot, get_snapshot_info, read_nodes and download_snapshot with the figma_ prefix for individual snapshots.
* `figma_compare_nodes` takes fileKey, fromVersion, toVersion, fromNodeId and toNodeId. For two designs in the same file save, pass that version twice. Re-submit the same tool to poll. Root nodes pair explicitly. Descendants match by ID, then by kind and text or layer name for equal-size groups in document order. Unmatched rows appear as additions and removals. Renames, duplicated labels and layout changes can create false matches. Inspect match and both paths. Positions are relative to each root. Results describe design alternatives and cannot date an edit.
* `figma_generate_diff_preview` takes the same pair, with both node IDs or neither. It generates a private offline HTML report. Concatenate html chunks verbatim, then verify sha256 of the UTF-8 bytes. Changes are capped at 500 rows or 1 MiB in the preview. Check truncated. Use comparison tools for full detail. Whole-file previews render the first six changed nodes per side, node previews render each root. Images use version-pinned Figma PNG exports up to 1 MiB each. Missing images fall back to labels. Check rendered counts. A rendered report contains design data. Do not publish it without permission.

Example optional preview argument for alternative right-side states and title overlays

```json
{"variants":{"states":[{"id":"12:3","label":"Closed"}],"ticker":{"anchor":"10:9","items":[{"id":"12:5","label":"Index"}]}}}
```

Use same-size alternate frames. The anchor must be inside the right root. Controls only change the demonstration. The original roots determine all differences.

## Benchmark

Use a dedicated empty cache for each run. The OP-specific harness reads a credential from the existing gateway secret store. Pass worker image, adapter image, file key and two pinned versions to ops/bench.sh with ops/bench.mjs on standard input. It records end-to-end processing, 20 warm reads and separate process high-water marks. Compare result.json from both IPC directories before switching the gateway. Keep private fixtures out of git.

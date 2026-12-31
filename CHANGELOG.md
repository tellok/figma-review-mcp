# @tellok/figma-review-mcp

## 1.8.3

### Patch Changes

- 61ded28: Simplify the performance gate to a single standard same-runner ABBA mode across all 20 metrics, removing the redundant `--scale`, `--strict`, and `--relative-gate` flags and `quick` budgets.

## 1.8.2

### Patch Changes

- 647091c: Recheck both saved Figma revisions before reusing snapshots or comparisons. Pass jobId and numeric versions to continue a ready page, compact or overview result for up to 15 minutes without further Figma access checks. Restart at offset 0 without jobId to refresh permissions and revisions.

## 1.8.1

### Patch Changes

- 993219e: Fix get_figma_data failing on depth-limited auto layout frames when Figma omits their children. Preserve explicit alignment at the depth boundary.

## 1.8.0

### Minor Changes

- 02f755f: Export current or historical Figma nodes as PNG, JPG, SVG or PDF with figma_export_node_images. Allow twelve tools on /mcp at the gateway.

### Patch Changes

- ed54c02: Move the public figma-diff-review files to SKILLS/ at the repository root. Keep the Skill URI, resource contents and guide tool unchanged.

## 1.7.0

### Minor Changes

- 92cd660: Bundle only figma-diff-review and checklist.py. Refresh Skill discovery after upgrading. The previous Skill URI and file paths are retired. Calling figma_get_skill_guide without arguments still returns the current guide.

## 1.6.1

### Patch Changes

- 6084eb2: Restore nested Skill frontmatter and minimal resource integrity records for gateway discovery. Keep the six files, standalone resource metadata and guide tool unchanged.

## 1.6.0

### Minor Changes

- 3f042d6: Bundle the Figma fidelity Skill, both reference guides, the resumable ledger and the review checklist in the single image. Expose native Skills, read-only resources and figma_get_skill_guide on /mcp and stdio. Preserve the isolated /compat design endpoint.

## 1.5.0

### Minor Changes

- 9625b10: Package the MCP server, supervised snapshot worker and on-demand Go scanner in one image. Switch deployments to one container with a private Unix socket and a persistent cache. Retire the separate worker image.

## 1.4.0

### Minor Changes

- 5807185: Add a loopback Streamable HTTP server with separate authenticated review and compatibility endpoints while retaining standalone stdio support.
- f823999: Add overview, compact and detail views for paginated review of large comparisons, with module grouping and exact change-ID lookup.

### Patch Changes

- 31dbd07: Fix worker release acceptance on noexec temporary filesystems while retaining the real SIGKILL and recovery checks.

## 1.3.3

### Patch Changes

- 0aa5cc2: Reduce large design indexing memory, reuse immutable checkpoints across edits and return structured retry guidance for transient design reads.

## 1.3.2

### Patch Changes

- b4bc4ef: Keep live Figma probes, downloads and projections unversioned. Isolate live and explicitly pinned cache entries and verify each response against the corresponding probe.

## 1.3.1

### Patch Changes

- 02315db: Validate version and lastModified together on design reads. Isolate snapshots, projections and overlapping reads after edits that retain the same version.

## 1.3.0

### Minor Changes

- cc3316f: Add get_figma_data with live version checks, bounded indexed subtree reads and Acuvity-compatible YAML or JSON extraction. Route figma_get_file and figma_get_file_nodes through the resident cache. All design reads require the paired worker and SNAPSHOT_SOCKET.

## 1.2.4

### Patch Changes

- 465859e: Include the full Go scanner module in the Worker image. This release delivers faster indexing, filtering and report generation, correct concurrent pagination, and crash-safe cache migration with cross-process locking. The preceding 1.2.3 image build did not publish.

## 1.2.3

### Patch Changes

- f06ac1b: Speed up snapshot indexing, comparisons, filtering and report generation. Fix concurrent pagination and protect cache upgrades from interrupted writes and cross-process cleanup. Preserve report ordering and reuse unchanged nodes across JSON formatting changes.

## 1.2.2

### Patch Changes

- ce2f163: Publish the adapter and snapshot worker together for Linux AMD64 and ARM64. Verify each platform by its own digest and attach the release manifest with pinned pull commands.

## 1.2.1

### Patch Changes

- Reserved source tag for the first multi-platform build. Registry verification failed before a paired release was available. Keep using 1.2.0 until a verified pair is published.

## 1.2.0

### Minor Changes

- Added resident adaptive warming, structural indexes and shared version-pair comparisons.

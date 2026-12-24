# @tellok/figma-review-mcp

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

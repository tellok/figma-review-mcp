---
"@tellok/figma-review-mcp": patch
---

Fix get_figma_data failing on depth-limited auto layout frames when Figma omits their children. Preserve explicit alignment at the depth boundary.

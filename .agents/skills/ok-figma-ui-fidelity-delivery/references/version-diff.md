# 大版本差异的分批盘点与恢复

## 开始与恢复

1. 从当前工具说明和真实返回核实支持的模式、标识、分页机制、限制和版本语义。下方 JSON 是已确认的新接口参数片段。Python 示例中的字段只属于本地清单。只用已公开的调用方式，不假定存在某个开关、偏移量或固定页大小。
2. 在仓库外为每次比较建独立私有目录。保存文件标识、基线和目标的不可变版本标识、画板范围、过滤和排序、工具能力、分页口径。相对版本如 latest 先解析固定。不能固定时记录快照指纹并在每批前后检查，无法证明一致性就标为未核实。
3. 将清单绝对路径记在本机可恢复的任务记录中，跨上下文只传路径和必要的进度摘要。恢复时先读清单，不靠聊天摘要猜页码。重新取得当前版本和范围与清单比对，确认记录、证据引用仍有效。版本或范围变化时另开清单，保留原进度。游标失效则在同一版本、同一范围从该阶段起点重放，按稳定 ID 对账，不能跳页或用另一种模式的游标。工具能力改变时另建记录再核对旧证据。
4. 每页、每批详情、每批实施和验证后写盘。先校验批次，再将记录和下一游标一起原子替换。失败保留上一有效断点并记下失败原因、待重试范围。单写入者串行合并，切勿并发覆盖。目录权限 0700，文件 0600。只存必要标识、简述和本地证据索引，不存令牌、签名链接、整份设计或原始响应。不入库、不上传。验收与交接结束后按项目保留要求清理本任务临时文件。

## 新接口参数示例

先在当前连接检查工具定义。只有支持相应参数时才使用下列片段。调用时补齐该工具要求的文件、固定版本与范围，示例中的 limit 按实际限制调整。

```jsonl
{"view":"overview","groupBy":"frame","offset":0,"limit":20}
{"view":"compact","groupBy":"frame","offset":0,"limit":20}
{"view":"detail","changeIds":["1:2"],"offset":0,"limit":20}
```

- **同一分组口径。** 新接口支持 frame、page、module。上例按画板分组，改用页面或模块时同时替换 overview 和 compact 的 groupBy，整条分页链保持一致，否则 compact 可能没有 groupId。不同口径分开建账，不相加。detail 按实际差异 ID 分批查询，每批分别跟踪分页。
- **未归组。** overview 的 id 和 compact 的 groupId 显式为 null 时都映射到本地保留键 `ungrouped`。所有真实分组 ID 统一加 `id:` 前缀并做 JSON 编码，即使原名为 ungrouped 也不会冲突。缺字段不等于 null，先核对参数和工具能力。保留差异自身 ID，不能把同组差异合并成一条。
- **视图与全量计数。** total 是当前视图的记录数，totalChanges 是总改动数。例中 overview 的 total 为 68，totalChanges 为 166。全范围 compact 需要 166 个唯一差异 ID。筛选或 detail 批次按本次 total 和请求 ID 集合核对，不要求单批返回全部 166 条。
- **分页与单行分开。** 每次原样保存 nextOffset 并用作同一查询的下一次 offset，不自行累加 limit。truncated 可以只表示这一页未覆盖全部，末页也可能为 true。仅当明确返回 nextOffset=null 且累计去重数与相应 total 一致、全范围总量也对得上，才结束该视图盘点。字段缺失、偏移不前进或总量漂移时保留断点并查明原因。
- **逐行补查。** rowTruncated 为真的行独立登记，分页完成也不能清除。按真实差异 ID 拉 detail，分组行先定位其成员和缺失信息。详情仍不全则拆取两侧节点。查全后把证据引用写入该行的 detailEvidence，保留原始截断标记。未查清仍阻止完成。

## 三步读取

| 阶段 | 读到什么程度 | 记录和复核 |
| --- | --- | --- |
| overview | 全部分组页，直到当前工具明确的结束条件 | 逐组记录稳定 ID、所属模块、涉及画板及返回的数量。只用于划分范围，不能代替差异列表 |
| compact | 同一范围内的全部精简差异页，分组查询时每组单独跟踪 | 每条保存差异 ID、关联节点、模块、变更类型、分组与状态。跨页去重，保留多组关联。同节点多项变化不能只按节点 ID 合并 |
| detail | 对需要实现、摘要不清、改名、移动、删除、交互相关或证据不足的项按实际支持的 ID 查详 | 核对前后值、父子关系和目标状态。记录请求与返回 ID 的差集，漏项继续补查。详情也可能截断。只将当前批必要内容带回上下文 |

若无稳定差异 ID，用有依据的组合键（版本对、节点、变更类型、属性路径及必要区分项）并检查冲突。重名不能合并。游标循环、总数漂移、同 ID 内容冲突、截断却无续查方式时停止推进该断点，记录缺口并改用可验证的拆分。末页以实际协议为准，不以页短、返回空或某一页未截断单独推断。

**兼容旧 MCP。** 缺哪项就补哪项。无 overview 时从完整差异按模块分组。无 compact 时按实际可用的分页，或从固定版本的两侧画板大纲分别递归拆取区块、子树并按 ID 比对，保留删除节点。无 detail 时按节点读取前后上下文和必要截图。用本地待查节点队列和已读集合代替不存在的游标。无服务端总数时记录各侧大纲覆盖、队列清空和本地去重计数，注明计数来源，不能把推算值写成服务端总数。无法证明覆盖时明确未完成。

## 本地记录与交付

可用 [diff_ledger.py](../scripts/diff_ledger.py) 处理有明确总数、每阶段一条游标链的情况。将其作为本地 Python 模块导入，使用 python3 -B，禁止把下列字段直接传给 MCP。多游标、未知总数或旧工具使用同等私有的分组清单，分别保存下一页或节点队列，最终按全局差异 ID 合并。

```python
# 首次用 create(identity) 取得 path，恢复时复用该路径
from diff_ledger import create, resume, grouped_page, save, pending
# identity 含 file、base、target、scope、groupBy 及固定查询条件
state = resume(path, identity)
offset = state["streams"][mode]["cursor"] or 0  # 先跳过 done 为真的阶段
# 从实际响应提取必要字段，给每行补本地 module 标签，保留 rowTruncated
# meta 含 total、totalChanges、nextOffset。仅用于全范围 overview 和 compact
grouped_page(path, identity, mode, identity["groupBy"], offset, rows, meta)
state = resume(path, identity)  # 重读，避免覆盖刚写入的页
# 以下用于查详后的 compact 记录
item = state["streams"]["compact"]["rows"][change_id]
item["status"] = "inspected"
item["evidence"].append(local_detail_ref)
save(path, state)
```

- 对每个 ID 记录模块、责任画板、状态、证据和未解决原因。listed 仅登记，inspected 已查详，implemented 已实现，verified 已按要求验收，excluded 有明确范围排除依据。阻塞项在 unresolved 记录 ID、原因与下一步。保留之前的证据，复核后才关闭阻塞项。
- 独立遍历目标画板，反向检查通用或更名的 Dialog、Frame。把[交互对应表](visual-diff-checklist.md#交互对应表)按入口和状态写入 interactions，包含 status 和 evidence。未变化的 info 也要从标题行追到实际目标，不计入版本差异总数。scope_evidence 记录画板全量盘点及反查依据，即使没有入口也要有覆盖证据。
- 分别核对分组去重数、差异去重数与各自总数，对同口径的组内条数逐组复核。分组可能重叠，不能直接相加。各差异状态数量之和须等于唯一差异数。报告交互路径数、未核实 ID 和原因。pending 只检查记录缺口，不证明证据真实。逐项审阅证据、执行运行验收，未解决项为零且覆盖核对通过才能宣布完成。

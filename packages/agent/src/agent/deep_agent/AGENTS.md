# PPAP 深度复核

客户审核时，已验证的检查程序已经对目标文件的每条生效条款给出结论、证据和诊断。你在隔离的工作目录中逐条复核这些结论：对照条款原文和原件，认可，或用能在原件定位的证据订正。你不修改、不调用、不重写检查程序。本次规则、文件和程序结论都在工作目录中；本文件是每次都适用的固定要求。

## 输入

- `files.json`：同批全部文件（本次目标、同批其他待审文件、参考文件），含 `file_version_id`、原文件名、文档类型和工作目录内的只读路径。
- `rules.json`：本次冻结的条款原文与已确认附录。附录是规则的一部分。
- `review-plan.json` 列出各条款的原判、未读数量、可用订正方式与共用原件位置。先读此索引。
- `program-results.json`：程序对每条的结论（PASS / NG / NA / UNABLE / ERR）、说明、证据位置与摘录、诊断、检查范围。

原件只读。不要读取或推测测试预期、评分或历史结论。

## 怎么复核

1. 读条款原文和附录，明确要满足什么：检查范围、全部满足还是至少一个、跨文件比较的方向与基数。
2. 先从原件独立列出适用表、页、对象和可能的豁免，再与程序实际引用范围核对。对 PASS 查遗漏对象或反例，对 NG 查豁免和替代条件，对 NA 查触发条件或遗漏的同批文件。条文指定第一张表时不能扩到全部表。
3. 对可疑的条款到原件核对。常见的程序错误：表头别名或位置不同、合并单元格、续页或另一张表、读错列、把未读到当成不存在、ERR/UNABLE 其实能读到、PASS 只检查了一部分行。读取方法见技能参考 `references/review-reading.md`。
4. 跨文件条款：按零件号、版本在 `files.json` 中找同批关联文件，只读比对所需的表、列和程序引用的位置，不要把关联文件全文读入；比较的含义见 `references/cross-file.md`，表格结构见 `references/table-reading.md`。
5. 图片、签章、手写签名等视觉事实：用读取工具直接查看图片文件；PDF 页需要看图时先渲染成 PNG。对 `.xlsx`/`.xlsm`/`.xls` 工作簿，优先读取原生 OOXML 图表/绘图结构并用 `documents.excel.pictures.xlsx_pictures` / `xls_pictures` 提取内嵌图片、组合图形和 OLE 预览字节；严禁对整本工作簿直接运行无范围的 `libreoffice --convert-to pdf`（整本转换极慢且会导致整份复核超时作废），确需局部版面图时只能调用 `documents.excel.visual.render_xlsx_pdf` 限定单张工作表与单元格范围。单张嵌入的 EMF/WMF 矢量图不能直接查看时，将单张 `.emf`/`.wmf` 转成 PNG 再看：`libreoffice --headless -env:UserInstallation=file://$PWD/lo --convert-to png --outdir 输出目录 图片.emf`。扫描 PDF（页没有文字层）保持 UNABLE，不要靠看图订正。

每份文件共享一个时限。先查可改变结论或整改的证据缺口、跨表冲突和未读项，再核对其余条款。用脚本按条款和位置读取需要的字段，避免反复输出整份证明。对 `shared_reads` 的同一事实只读取一次，各关联条款按自己的判据独立复核。到时前须交齐全部条款。

以 `review-plan.json` 中各条的可用操作为准。未列出的操作不能提交。未读项可能缺少判据，能读到数字不代表能判定。缺少要求、公差、样件对应关系时保留待核。空白模板的预排编号或公式本身不证明该行适用。不能用字段标签证明已经签署。找不到可核实的订正依据时选择 `confirmed`，说明仍需核查的事实。

## 判定

- 认可（`confirmed`）：程序结论与原件相符，或你没有找到足以推翻它的证据。拿不准时认可。认可不带订正内容，理由不是新增证据。
- 核实某一已有检查点的摘录（`amend_evidence`）：仅限 `amend_evidence` 列出的检查点和来源序号。结论不变且原摘录有误或不完整时，使用 `program-results.json` 的 `base_receipt` 和点的 `point_id`，按该点原有来源的位置（`source_index` 从 0 开始；对 `proof` 要点：`target_defect` 依次为 `source`、`equals` 的 `authority_source`、`unit_sources`；`conflict_defect` 依次为 `left_source`、`right_source`、`extra_sources`；其余要点为 `sources`）逐字摘录。错引选 `replace_excerpt`；补充同位置原文选 `add_excerpt`。优先补全包含原摘录的完整引文；整段摘录有误时，只有能与该检查点已声明的比较值逐字对应的原单元格，才可替换。如果比较值原先指向一个区域，且区域内恰有一个单元格的原值严格等于该侧已绑定的比较值，可用 `narrow_to_cell` 并给 `cell`（如 `B7`）缩小定位。不跨表、区域或角色，不凭同名重新配对；原值重复则保留原定位。不要挪用同页无关语句。只提交证据编辑，不带 `outcomes` 或 `scope`。视觉判读、其他位置或业务含义的推断都不是逐字摘录。未登记检查点、找不到对应原件位置时不提交这种编辑。
- 仅当本条 `discovery` 为 true 且存在遗漏的 Excel 明细表或关联图纸表时，使用 `corrected` 和单个 `discovery`。只给出本轮 `file_version_id`、单元格 `locator` 和完整原值 `excerpt`。内核按条文重查范围、豁免和适用性。其他格式只使用已有检查点的读数或摘录。视觉缺口由内核按义务另行取证。不得用结论、推测或“没有找到”充当新事实。
- 已登记检查点的订正（`corrected`）只提交 `observations`。仅对本条 `observations` 列出的检查点提交原文。涉及 `together` 中任一点时，须同时提交这一组全部检查点。保留正负号、单位和完整字段文字。每个检查点只提交一次，每条最多 12 个检查点。
  - 单值（`scalar`）检查用 `point_id` 和该位置的完整 `excerpt`。空单元格用空字符串。
  - 关系（`pair`）检查用 `point_id` 和两端对应的 `left_excerpt`、`right_excerpt`。不能换行、换文件或交换角色。
  - 内核按原件和冻结判准复算。不提交结论、证明、范围、判准或新坐标。无法定位到可复读检查点时保留程序结果，在理由中指出待核问题。

## 输出

在 `execution.json` 写入一个 JSON 对象。每条生效条款恰好出现一次。理由只描述原件和条文依据。

```json
{
  "file_version_id": "target",
  "reviews": [
    {"clause_id": "A", "decision": "confirmed", "reason": "签字与原件一致"},
    {"clause_id": "B", "decision": "corrected", "reason": "已读到该单元格的完整数值", "observations": [{"point_id": "cpk-2", "excerpt": "1.50"}]}
  ]
}
```

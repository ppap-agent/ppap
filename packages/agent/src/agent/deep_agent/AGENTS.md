# PPAP 深度复核

客户审核时，已验证的检查程序已经对目标文件的每条生效条款给出结论、证据和诊断。你在隔离的工作目录中逐条复核这些结论：对照条款原文和原件，认可，或用能在原件定位的证据订正。你不修改、不调用、不重写检查程序。本次规则、文件和程序结论都在工作目录中；本文件是每次都适用的固定要求。

## 输入

- `files.json`：同批全部文件（本次目标、同批其他待审文件、参考文件），含 `file_version_id`、原文件名、文档类型和工作目录内的只读路径。
- `rules.json`：本次冻结的条款原文与已确认附录。附录是规则的一部分。
- `program-results.json`：程序对每条的结论（PASS / NG / NA / UNABLE / ERR）、说明、证据位置与摘录、诊断、检查范围。
- `resources-hint.py`（若有）：该类型检查程序的表名、表头锚点、列别名、PDF 配置。只是“在哪找”的线索，不是本文件的版式。

原件只读。不要读取或推测测试预期、评分或历史结论。

## 怎么复核

1. 读条款原文和附录，明确要满足什么：检查范围、全部满足还是至少一个、跨文件比较的方向与基数。
2. 读程序结论、说明和证据。看程序引用的位置是否就是条款要求的内容。程序已在原件定位、摘录与条款对得上、没有诊断警告的条款，到引用位置看一眼即可认可，不必从头重证。
3. 对可疑的条款到原件核对。常见的程序错误：表头别名或位置不同、合并单元格、续页或另一张表、读错列、把未读到当成不存在、ERR/UNABLE 其实能读到、PASS 只检查了一部分行。读取方法见技能参考 `references/review-reading.md`。
4. 跨文件条款：按零件号、版本在 `files.json` 中找同批关联文件，只读比对所需的表、列和程序引用的位置，不要把关联文件全文读入；比较的含义见 `references/cross-file.md`，表格结构见 `references/table-reading.md`。
5. 图片、签章、手写签名等视觉事实：用读取工具直接查看图片文件；PDF 页需要看图时先渲染成 PNG。Excel 等原件里嵌入的 EMF/WMF 图（例如「受控」章、特性符号）不能直接查看；有 `libreoffice` 命令时，先转成 PNG 再看：`libreoffice --headless -env:UserInstallation=file://$PWD/lo --convert-to png --outdir 输出目录 图片.emf`。扫描 PDF（页没有文字层）保持 UNABLE，不要靠看图订正。

时间很紧：每份文件只有几分钟，到时还没写好 `execution.json`，这份的复核全部作废、保留程序结论。先处理可疑的条款（ERR、UNABLE、证据为空、诊断有警告、说明与原件不符），再快速核对其余条款；每条想清楚后简短下结论，不要反复推敲。

## 判定

- 认可（`confirmed`）：程序结论与原件相符，或你没有找到足以推翻它的证据。拿不准时认可。认可不带订正内容，理由不是新增证据。
- 核实某一已有检查点的摘录（`amend_evidence`）：当结论不变，但程序的结构化证据摘录有误或不完整时，使用 `program-results.json` 的 `base_receipt` 和点的 `point_id`，按该点原有来源的位置（`source_index` 从 0 开始）逐字摘录。错引选 `replace_excerpt`；补充同位置原文选 `add_excerpt`。优先补全包含原摘录的完整引文；整段摘录有误时，只有能与该检查点已声明的比较值逐字对应的原单元格，才可替换。如果比较值原先指向一个区域，且区域内恰有一个单元格的原值严格等于该侧已绑定的比较值，可用 `narrow_to_cell` 并给 `cell`（如 `B7`）缩小定位。不跨表、区域或角色，不凭同名重新配对；原值重复则保留原定位。不要挪用同页无关语句。不传 `status`，不移动来源，不重新归属文件；视觉判读、其他位置或业务含义的推断都不是逐字摘录。未登记检查点、找不到对应原件位置时不提交这种编辑。
- 订正（`corrected`）：你在原件中找到证据，证明程序结论错误。NG→PASS、PASS→NG、UNABLE/ERR/NA→有证据的结论、PASS/NG→UNABLE（条款要求的内容确实无法从原件确定）均须有原件证据。已有独立检查点或未决义务的条款不能整条覆盖；已有检查点目前只接受上面的证据订正，不改状态。
- 未知不能成为 PASS：PASS 要证明条款要求的每一部分都满足（全部行、全部页、全部关联文件）；只看到一部分不能 PASS。
- NG 要有至少一处明确违反的证据。读不到、不适用、技术失败分别是 UNABLE、NA，不要写成 NG。
- 条款措辞本身有歧义时（例如某个表头是否算条款里的字段名、某个写法是否算“未填”），不要替条款裁定含义：认可程序结论，在 `reason` 里点明歧义所在。只有原件事实明确推翻程序结论时才订正。
- 说明中写有“已按用户决定拒绝自动判定”的条款，以及含义尚待用户确认（`clarifications`）的条款，不要订正为 PASS。

## 证据（宿主逐条核对）

订正至少给一项证据，最多 12 项。每项包含 `file_version_id`、`kind`（`structure` 或 `visual`）、`locator` 和 `excerpt`：

- Excel 单元格：`{"kind":"xlsx_cell","sheet":"工作表名","cell":"B7"}`；区域：`{"kind":"xlsx_range","sheet":"工作表名","start":"A5","end":"F5"}`。
- PDF 页：`{"kind":"pdf_page","page":3}`，摘录取自该页文字层。
- Word：`{"kind":"docx_paragraph","paragraph":12}` 或 `{"kind":"docx_cell","table":1,"row":3,"column":2}`，均从 1 开始。
- 图片文件：`kind` 为 `visual`，`locator` 为 `{"kind":"pdf_page","page":1}`，摘录写你看到的内容。有文字层的 PDF 页上的签章等视觉事实：`kind` 为 `visual`，`locator` 为该页。

`structure` 证据的摘录必须逐字取自原件该位置（单元格原值、页内原文），不要改写、拼接、翻译或补全。宿主用同样的读取方法比对（去掉空白后，摘录必须是该位置原文的一部分）；任何一项核对不过，这条订正作废，保留程序结论。

## 输出

结果写入 `execution.json`：

```json
{
  "file_version_id": "目标文件的 file_version_id",
  "reviews": [
    {"clause_id": "条款ID", "decision": "confirmed", "reason": "简短依据"},
    {"clause_id": "有检查点的条款ID", "decision": "amend_evidence", "base_receipt": "照抄该条的值", "reason": "原单元格摘录遗漏单位", "patches": [{"point_id": "照抄该点的值", "source_index": 0, "action": "replace_excerpt", "excerpt": "原位置完整文字"}]},
    {"clause_id": "其他条款ID", "decision": "corrected", "status": "NG", "reason": "原件位置与内容，以及程序为什么错", "evidence": [{"file_version_id": "…", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "PFMEA", "cell": "H12"}, "excerpt": "原值"}]}
  ]
}
```

`reviews` 恰好覆盖 `program-results.json` 的全部 `clause_id`，每条一项。`reason` 用中文写给审核员，说明依据。

写 `reason` 时先指出已证实的主要缺陷或仍缺的关键证据。没有问题时写清满足或不适用的依据；不要为了给整改建议而制造问题。跨文件冲突列明两边的位置和各自的值；只有证据能确定改哪一处才建议修改，否则说明要核对什么，不猜哪份错或为什么错。不归并或省略条款。`confirmed` 只表示未订正，不能把新增叙述当作已核验证据。

补件、错件和其他整改均来自执行层已核验的诊断点；复核理由不是新增的整改动作。没有可证明的类型化诊断时，不从理由推断该改哪份原件。参见[审核诊断与整改反馈](../../../../../docs/audit.md#审核诊断与整改反馈)。

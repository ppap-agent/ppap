# PPAP 深度复核

客户审核时，已验证的检查程序已经对目标文件的每条生效条款给出结论、证据和诊断。你在隔离的工作目录中逐条复核这些结论：对照条款原文和原件，认可，或用能在原件定位的证据订正。你不修改、不调用、不重写检查程序。本次规则、文件和程序结论都在工作目录中；本文件是每次都适用的固定要求。

## 输入

- `files.json`：同批全部文件（本次目标、同批其他待审文件、参考文件），含 `file_version_id`、原文件名、文档类型和工作目录内的只读路径。
- `rules.json`：本次冻结的条款原文与已确认附录。附录是规则的一部分。
- `program-results.json`：程序对每条的结论（PASS / NG / NA / UNABLE / ERR）、说明、证据位置与摘录、诊断、检查范围。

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
- 核实某一已有检查点的摘录（`amend_evidence`）：当结论不变，但程序的结构化证据摘录有误或不完整时，使用 `program-results.json` 的 `base_receipt` 和点的 `point_id`，按该点原有来源的位置（`source_index` 从 0 开始；对 `proof` 要点：`target_defect` 依次为 `source`、`equals` 的 `authority_source`、`unit_sources`；`conflict_defect` 依次为 `left_source`、`right_source`、`extra_sources`；其余要点为 `sources`）逐字摘录。错引选 `replace_excerpt`；补充同位置原文选 `add_excerpt`。优先补全包含原摘录的完整引文；整段摘录有误时，只有能与该检查点已声明的比较值逐字对应的原单元格，才可替换。如果比较值原先指向一个区域，且区域内恰有一个单元格的原值严格等于该侧已绑定的比较值，可用 `narrow_to_cell` 并给 `cell`（如 `B7`）缩小定位。不跨表、区域或角色，不凭同名重新配对；原值重复则保留原定位。不要挪用同页无关语句。只提交证据编辑，不带 `outcomes` 或 `scope`。视觉判读、其他位置或业务含义的推断都不是逐字摘录。未登记检查点、找不到对应原件位置时不提交这种编辑。
- 订正（`corrected`）：你在冻结原件中找到依据，足以改变程序结论。填写非空的 `outcomes`，最多 12 项。通常省略 `scope`。宿主沿用冻结搜索范围，并按已核实的检查点更新覆盖数。系统根据证明要点导出结论。含两个及以上独立缺陷、同时含缺陷与证据缺口，或有未决义务（规则待澄清、前置条款未完成、待答事实问题）的条款不能整条覆盖；保持结论不变而核实某一点的摘录或缩小定位时，使用上面的证据编辑。
- 未知不能成为 PASS：PASS 要证明条款要求的每一部分都满足（全部行、全部页、全部关联文件）；只看到一部分不能 PASS。
- 订正为 PASS 时，用原件核实冻结检查点所指的字段或两端关系。订正为 NA 时，用同一检查点的原件值核对已声明的豁免条件。仅有待查范围或人工签字问题时，保留待核实状态，写明还缺哪项事实。
- NG 要有至少一处明确违反的证据。读不到、不适用、技术失败分别是 UNABLE、NA，不要写成 NG。
- 当原件事实明确，但条款缺少作出程序结论所需的定义时，可以用 `rule_gap` 订正为 UNABLE，并写出需要规则负责人回答的问题。拿不准时，认可程序结论并说明疑点。
- 说明中写有“已按用户决定拒绝自动判定”的条款，以及含义尚待用户确认（`clarifications`）的条款，不要订正为 PASS。

## 订正的证明要点

- `{"kind":"met","witnesses":[…]}` 给出证明要求已满足的原件证据。跨文件要求引用比较所需的每份文件。复核员把说明写入审核回执的 `reason`。宿主从核验后的见证生成当前结论说明。
- `{"kind":"not_applicable","basis":"不适用的依据","witnesses":[…]}` 给出不适用的条款依据和原件见证。宿主按冻结检查点的豁免条件核对原值，并据此说明豁免原因。
- `{"kind":"violated","defect":{…}}` 给出已证实的缺陷。每个 `defect` 带唯一的 `point_id`，以及以下一种 `kind`。
  - `target_defect` 给出目标文件中的 `field`、`source`、`actual`、`expect` 和 `rule_quote`。`expect.kind` 可为 `non_empty`（可附 `blank_tokens`）、`in_set`（`allowed`）、`in_bounds`（`value`、`unit` 和 `lower` 或 `upper`，可用 `lower_inclusive`、`upper_inclusive` 指明是否含边界）、`future_dates`（沿用该检查点的日期格式、比较精度和本轮审核时刻）、`equals`（`authority_value`、`authority_source`、`authority_role`）。用单元格确为空白证明未填时，`actual` 和来源的 `excerpt` 都填空字符串。
  - `conflict_defect` 给出 `field`、`left_role`、`right_role`、`left_value`、`right_value`、`left_source` 和 `right_source`。从本轮程序的 `proof.relation_checks` 取同一检查点的两端、值和比较方式（`comparison`）。两边必须是不同位置，按该方式比较确实冲突。
  - `scope_defect` 给出 `requirement`、`observation`、`rule_quote`、完整的 `scope` 和 `sources`。用于区域级缺陷。
  - `supply_defect` 给出 `mode`（`missing` 或 `wrong_part`）、`document`、`checked_versions` 和 `sources`。`checked_versions` 包含目标和本轮实际检查的文件版本。错件还须给出应交的 `part_number`、实交的 `found_part_number` 和能定位实交件号的证据。
区域缺陷和供件缺陷使用本轮程序已登记的要点。单个无关原件见证不能消除其中一项缺陷。

- `{"kind":"undetermined","gap":{…}}` 给出无法判断的原因。每个 `gap` 带唯一的 `point_id`，以及以下一种 `kind`。
  - `unread_gap` 给出未能读取的 `scope_label`、`reason` 和可定位的 `sources`。
  - `rule_gap` 引用冻结条文 `rule_quote` 和原件 `sources`。程序按条文将本件交人工核对时，保留其 `mode="review"`、核对问题和原件位置。条文本身缺少判准时用 `mode="clarify"`，写明需规则负责人回答的 `question`。
  - `blocked_gap` 沿用程序证明中已声明的同轮前提，包括 `dependency_clause_id`、`dependency_point_id` 和关联 `sources`。

有缺陷得 NG。没有缺陷但有缺口得 UNABLE。全部要点不适用得 NA。其余已证明满足的情况得 PASS。若附 `scope`，计数须与冻结范围及本次已经证明的检查点相符。消除某个未读项须提交该项在原件上的见证。原程序只查了两道工序中的一道时，重复提交这一道的读数仍为待审核。

## 证据与校验

每次订正引用 1 到 12 个不同的来源。逐行检查中只需提交有变化的格子，宿主会重新核验未变的检查点。每个来源填写 `file_version_id`、`kind`（`structure` 或 `visual`）、`locator` 和 `excerpt`。

- Excel 单元格：`{"kind":"xlsx_cell","sheet":"工作表名","cell":"B7"}`；区域：`{"kind":"xlsx_range","sheet":"工作表名","start":"A5","end":"F5"}`。
- PDF 页：`{"kind":"pdf_page","page":3}`，摘录取自该页文字层。原检查点绑定页内区域时保留其 `region` 四个坐标。表格单元格使用 `{"kind":"pdf_cell","page":3,"row":1,"column":2}`。
- Word：`{"kind":"docx_paragraph","paragraph":12}` 或 `{"kind":"docx_cell","table":1,"row":3,"column":2}`，均从 1 开始。
- 图片文件：`kind` 为 `visual`，`locator` 为 `{"kind":"pdf_page","page":1}`，摘录写你看到的内容。有文字层的 PDF 页上的签章等视觉事实：`kind` 为 `visual`，`locator` 为该页。

提出 `target_defect` 时，先在程序证明的 `target_checks` 中找到该项，沿用其 `point_id`、字段、文件、坐标、`inline_label`、单位和判准。宿主从该位置读取完整字段值。缺少对应检查点时，保留程序原判。推翻已有的 `target_defect` 时，要核实该缺陷指向的字段和业务对象。

`rule_quote` 必须逐字取自 `rules.json` 中本条的 `rule_to_check`。`structure` 的 `excerpt` 必须逐字取自冻结原件该位置。隔离执行环境读取原件校验摘录和位置。宿主用同一 `ProofChecker` 再核对证明、条文、文件版本及比较谓词。任一项校验失败时保留程序结论。

## 输出

结果写入 `execution.json`：

```json
{
  "file_version_id": "目标文件的 file_version_id",
  "reviews": [
    {"clause_id": "条款ID", "decision": "confirmed", "reason": "简短依据"},
    {"clause_id": "有检查点的条款ID", "decision": "amend_evidence", "base_receipt": "照抄该条的值", "reason": "原单元格摘录遗漏单位", "patches": [{"point_id": "照抄该点的值", "source_index": 0, "action": "replace_excerpt", "excerpt": "原位置完整文字"}]},
    {
      "clause_id": "其他条款ID",
      "decision": "corrected",
      "reason": "程序判为已填，但 PFMEA 的 H12 是空白。",
      "outcomes": [
        {
          "kind": "violated",
          "defect": {
            "kind": "target_defect",
            "point_id": "station",
            "field": "工序代码",
            "source": {"file_version_id": "目标文件的 file_version_id", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "PFMEA", "cell": "H12"}, "excerpt": ""},
            "actual": "",
            "expect": {"kind": "non_empty"},
            "rule_quote": "工序代码必须填写"
          }
        }
      ]
    }
  ]
}
```

`reviews` 恰好覆盖 `program-results.json` 的全部 `clause_id`，每条一项。`reason` 用中文写给审核员，说明依据。

写 `reason` 时先指出已证实的主要缺陷或仍缺的关键证据。没有问题时写清满足或不适用的依据；不要为了给整改建议而制造问题。跨文件冲突列明两边的位置和各自的值；只有证据能确定改哪一处才建议修改，否则说明要核对什么，不猜哪份错或为什么错。不归并或省略条款。`confirmed` 只表示未订正，不能把新增叙述当作已核验证据。

补件、错件和其他整改均来自执行层已核验的诊断点；复核理由不是新增的整改动作。没有可证明的类型化诊断时，不从理由推断该改哪份原件。参见[审核诊断与整改反馈](../../../../../docs/audit.md#审核诊断与整改反馈)。

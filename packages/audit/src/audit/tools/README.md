# 检查工具

条款从下表所列模块直接导入函数。例中的 `doc` 是原件，`item` 是同批文件，`data` 是原件快照。客户表头、允许的别名、PDF 表格版式和条款要求由调用方提供。

| 用途 | 模块 | 最小用例 | 返回值 |
|---|---|---|---|
| 定位 | `audit.tools.locate` | `source_title_location(data, ("控制计划",))` | 文档自身标题的原件位置。找不到时返回 `None`。 |
| 定位 | `audit.tools.locate` | `form_labels(doc, "测量比较报告", signers, layout=layout, rows=10000, columns=10000)` | 标题及签署栏的位置、缺失标签和未能读取的内容。 |
| 定位 | `audit.tools.locate` | `title_key("控制计划（V2）")` | 用于完整标题匹配的规范文本。 |
| 定位 | `audit.tools.table_layout` | `strict_section(sheet, section_name, *required, optional=..., unit_roles=...)` | 用声明的角色确定同一行列位置；仅对明确允许的量值列解析表头单位，保留原表头。重叠、重复或冲突保留待确认。 |
| 读取 | `audit.tools.binary` | `read_header(doc)` | 原件实际编码、字节范围和容器信息，不由后缀判断编码。 |
| 读取 | `audit.tools.form_fields` | `selected(observation, "选项", exactly_one=True)` | 保留原件可核实的勾选、是否满足数量要求和原始摘录，也可用 `presence`、`filled` 核对必需栏。 |
| 读取 | `audit.tools.read` | `worksheets(ctx)` | 按原件顺序读取所有工作表，共用本条款的单元格依据。 |
| 读取 | `audit.tools.read` | `with table_view(doc, layout) as (book, evidence, gap): ...` | 当前原件可读的工作簿、PDF 转换依据和读取限制。退出时释放本次打开的工作簿。 |
| 读取 | `audit.tools.scan_transcription` | `path, manifest = readable_pdf(doc.path)` | PDF 的可读副本：扫描的表格页由视觉模型在两种分辨率下各转写一次、逐格比对后写成文字层，两次不一致的格写 `〔看不清〕`。`manifest` 列出转写页、各页看不清的格和失败页。没有扫描页、不是 PDF 或本次不允许调用模型时返回原件本身。`table_view` 已读副本；只认原页图形或签章的读取仍打开原件。 |
| 读取 | `audit.tools.read` | `labelled_values(sheet, ("截止日期",), rows=rows, columns=cols)` | 给定范围内标签右侧或冒号后的值，并记录读过的单元格。 |
| 读取 | `audit.tools.read` | `decimal_value("12.5%")` | `Decimal("0.125")`。布尔值、非数和无穷值返回 `None`。 |
| 读取 | `audit.tools.read` | `blank(0)` | `False`。空值和纯空白文本返回 `True`。 |
| 读取 | `audit.tools.read` | `read_form_text(doc)` | 读取表单正文及原件位置，给出已搜索的页、工作表或 Word 正文范围，并标明仍有未读内容。 |
| 读取 | `audit.tools.read` | `form.field_values(aliases, cite)` | 读取标签冒号后的值或同一行紧邻右侧的单元格，记录标签和值的来源。 |
| 读取 | `audit.tools.read` | `located_text(data, cell_location)` | 依次给出有内容的单元格、段落和页面文本块及其原件位置。 |
| 读取 | `audit.tools.read` | `has_unread_content(data, unread_visual=False)` | 标出仍有图片、未完成的页面或未知单元格的读取范围。 |
| 读取 | `audit.tools.read` | `evidence_source(doc.file_version_id, locator, value)` | 带文件版本、原件位置和摘录的一条依据。 |
| 读取 | `audit.tools.read` | `retain_source(sources, receipt)` | 去重并保留每份被引原件的位置。超过预算时优先移除同一原件较早的位置。 |
| 目视 | `audit.tools.visual` | `observe(item, fields, operation="uaes_original_visual_facts")` | 字段值、无法辨识的字段、读取失败原因和实际查看的位置。只有明确的 `False` 才表示确认不存在。 |
| 目视 | `audit.tools.visual` | `reading.state("issuer_seal")` | `present`、`absent`、`unreadable`、`unknown`。最后两项分别表示原件无法辨识和事实尚未核实。 |
| 目视 | `audit.tools.visual` | `is_present(state, unreadable=False)` | 原件确认存在或缺失时返回真或假。条款用 `False` 或 `None` 指定看不清的处理方式。尚未读取始终返回 `None`。 |
| 目视 | `audit.tools.visual` | `transcribe([image], prompt, schema)` | 按调用方提供的字段转写原件图像。调用方保留实际转写区域的位置。 |
| 同批 | `audit.tools.batch` | `related_files(batch, doc.file_version_id, ("图纸",), customer="UAES")` | 按提交顺序列出符合类型的其他原件。 |
| 同批 | `audit.tools.batch` | `has_unavailable_counterpart(batch, ("图纸",), customer="UAES")` | 检查已提交却无法读取的资料中是否可能有本次比对件。 |
| 同批 | `audit.tools.batch` | `original_name(item)` | 原上传文件名。缺少上传元数据时使用原件路径的文件名。 |
| 同批 | `audit.tools.batch` | `version_of(item)` | 本轮文件版本。旧输入使用其审核输入 ID。 |
| 同批 | `audit.tools.batch` | `kind_matches("E07", ("照片",), customer="UAES")` | 按指定客户登记的文件类型名称及别名查找。 |
| 同批 | `audit.tools.batch` | `counterpart_kind_matches("PFMEA", names, customer="UAES")` | 同批对端还可用登记为同一文件类型的其他名称匹配。 |
| 读取 | `audit.tools.layout_extractors` | `select_sheets(book, file_version_id=..., include=..., content_anchors=...)` | 按页签名词、锚点文本或显式兜底选出工作表，并返回带搜索范围的 `ReadScope`，只做零赋值读取。 |
| 读取 | `audit.tools.layout_extractors` | `bind_fields(sheet, specs, file_version_id=...)` | 按 `FieldBindSpec` 绑定表头内联、右侧或下方字段值，返回 `Read` / `MissingSlot` / `Unread` 与 `ReadScope`（`""`、`"/"`、`0`、`False` 原样保留为 `Read`）。 |
| 读取 | `audit.tools.layout_extractors` | `scan_detail_rows(sheet, file_version_id=..., columns=..., required_columns=...)` | 定位单行或多行合并表头，逐行提取 `DetailRow`（含声明单位列的表头单位及完整 `ReadScope`）。 |
| 读取 | `audit.tools.layout_extractors` | `observe_checkbox(options, file_version_id=..., cell_texts=..., visual_reading=...)` | 先读原生勾选符号，再按映射回退视觉观察；裸文字标签从不默认未勾选，保持 `Unread`。 |
| 证明 | `audit.tools.audit_ir` | `check_non_empty` / `check_in_set` / `check_in_bounds` / `check_equals` | 在条款层对零赋值 `RawFact` 施加空白策略、允许集合、上下界或权威一致性谓词，产出可由宿主 `ProofChecker` 逐项核验的 `ClauseProof`。 |
| 证明 | `audit.proofs` | `proof_all(*proofs)` / `proof_any(*alternatives, ...)` | 组合合取与析取条款证明，保留全部已证缺陷（4 类 `Defect`）与证据缺口（3 类 `Gap`）；任一析取分支读取未完备时只出 `UNABLE`，不伪造 `ScopeDefect`。 |
| 读取 | `audit.tools.audit_ir` | `read_field(row, role, cite=..., uncomputed=...)` | `FieldFact` 保留字段值和表头各自的位置、状态及单位声明；`SourceCoverage` 保留被选原件的读取限制。只携带事实。 |
| 定位 | `audit.tools.label_binding` | `bind_label(...).located(sheet, cell)` | 绑定显式标签，原格内联值或合并标签紧邻格；不跳到另一个字段。 |
| 读取 | `audit.tools.quantity_ir` | `parse_spec(TextAt("11±0.1 mm"))` | 支持跨客户物理量纲与单边规格（`>=`、`≤`、`Min`、`Max` 等），保留分量与单位出处；用 `.components()`、`.bounds()` 或 `.one_sided()` 选择比较表示。 |
| 读取 | `audit.tools.quantity_ir` | `parse_split_spec(TextAt("11 mm"), TextAt("±100 μm"))` | 名义值与偏差来自不同字段时按各自证据读取，不能拼接或借单位。 |
| 比对 | `audit.tools.quantity_ir` | `same_spec_text("10±0.1", "110±0.1")` | 完整规格不匹配；未带单位的写法比较不是物理单位推断。 |
| 比对 | `audit.tools.compare` | `all_of(values)`、`any_of(values)` | 组合真、假、未知。全部满足遇到反例即为假，任一满足遇到实例即为真。空输入返回未知。 |
| 比对 | `audit.tools.compare` | `compact(" Ａ B：")` | `"ab"`。保留零和布尔值的文字。 |
| 比对 | `audit.tools.compare` | `label_key(0)` | `""`。在查找文字标签时忽略零和假值。 |
| 比对 | `audit.tools.compare` | `missing(required, observed)` | 按要求顺序列出未观察到的项。是否能证明缺失由读取范围决定。 |
| 比对 | `audit.tools.compare` | `same_unique(left, right, key=normalize)` | 每侧唯一时才比较；没有读到或有多个候选均返回未知。 |
| 比对 | `audit.tools.compare` | `Interval(1, 2).holds(1.1, 1.9)` | 整段在内为真，完全分离为假，跨越边界为未知。 |
| 比对 | `audit.tools.compare` | `match_by_keys(rows, counterparts, keys=keys)` | 保留每条原记录及存在的对应记录；不能用来证明对端唯一。 |
| 比对 | `audit.tools.records` | `missing_fields(columns, {"名称": ("产品特性", "过程特性")})` | 列出没有观察到任一允许列名的必需字段。 |
| 比对 | `audit.tools.relations` | `matching_rows(rows, (key, field_keys), (part, part_keys))` | 所有指定的键必须在同一行有据，不能拼接不同记录的值。 |
| 比对 | `audit.tools.records` | `single(records)` | 只有一条记录时返回该记录，否则返回未知。 |
| 比对 | `audit.tools.records` | `matching_indices(row, peers, key=primary, tie_break=secondary)` | 比对完整主键；只有次键完整且唯一时才解歧。 |

规则组合：`audit.tools.rules.require(condition, passed=..., failed=..., unknown=...)` 给三值条件绑定理由；`rule_all(*requirements)` 合并同条款内的独立条件，保留所有未满足的理由。组合完成后由条款附上原件依据、范围和整改信息。传入的子条件不能各自携带这些输出元数据。全部子条件由 `require` 产生时，另记已得出真或假的断言数，不覆盖原证据检查数和扫描范围。混入旧式判定时不从其引文推算断言数。

诊断随条件产生，不从中文原因反推字段。证实且有位置的空栏用 `require_field`；两个已绑定原件值用 `MismatchPoint`，条文本身的数值边界用 `OutOfRangePoint`。对已证实但没有唯一改动位置的要求，用 `condition_failure(point_id=..., requirement=..., observation=..., sources=...)`：例如已核范围确实缺少一项，或多个备选条件均有各自的反例。它只给核对建议，不给任何一个来源编辑权限。未读范围用 `UnreadPoint`；确认本轮缺少关联原件用 `missing_document`；确认已提交的是另一个完整件号时，用 `wrong_document` 并绑定实际件号的原件位置。不从错误描述逆推诊断。

用 `diagnosed(result, *points, complete=...)` 附上同一次判定的证据，不改变状态。多项或双端比较缺一份见证，不拿另一处填空；有其他独立点则继续给出。引用须已在本条结果的原件依据中。只有相关不符合、未核范围及补件义务都有对应记录，才声明诊断完备。诊断不完备时保留原判及完整说明。

UAES 表单在 `audit.checker_lib.uaes.tables` 中共用 `filled_cells(sheet)`、`cell_text(cell)` 和 `cited_cell(ctx, ws, row, column)`。它们分别用于筛选候选单元格、比较候选文本、取得合并区域的原件锚点与值。

读取文件头和容器内图片数见 `documents.files.signature`。合并单元格与原件表格坐标见 `documents.table.reader`。检查结果的理由、判定与补件要求由条款函数给出。

# 单一强类型审核与证明管线：零赋值 Fact IR、携带证明的裁决（`ClauseProof`）与全客户 `@clause` 统一

2026-12-11 负责人裁定。承接 #380、#385、#389，PPAP 用程序语言（PL）形式化方法约束自然语言规则的执行与解释：从原件读取、条款求值、深度复核、人工事实复算到四端整改投影，只保留一条强类型单向管线。无论是 Python 检查程序还是深度复核模型，都不能直接凭字符串宣布结论，必须交出绑定冻结原件坐标与条文引文的**可机械核验证明（`ClauseProof`）**；结论状态（`status`）、面向报告与 SQE 的判定说明（`reason`）以及面向供应商的整改动作（`problem` / `fix`）全部由同一证明树确定性导出，让“无证据 PASS”“无结构化反例 NG”“理由与整改动作失步”在类型上不可表示。

现状：`packages/audit` 与下游投影处于三代并存的半程状态：
1. **执行器三代同堂**：`audit_runtime.py` 同时维护 `checker:create_audit` 工厂、`@clause` 和无消费者的裸 `check(context)`；理想 `L01`–`L17`（91 条）与蔚来 `N01`–`N17`（100 条）仍停留在 `ExcelAgent` + `GuardStop` 异常流，结构化诊断产出为 0。
2. **IR 未普及且边界混杂**：试点 `audit_ir.py` 仅 3 个文件调用；旧 `RuleContext` 把物理读取与占位符判空（`filled_tokens` / `missing_tokens`）混在资源层，而真实规则中同一符号（如 `"/"`、`"NA"`、`"待定"`）在相邻条款甚至同表不同工序行的空值语义完全相反（如 `L02:1` 视为空、`L02:2` 视为有值、`CP:1` 按工序豁免、`PSW:1` 算通过但提醒）。
3. **双写与自由文本逃生舱**：UAES 19 个叶子普遍在条款里重复求值（先手拼 `reason` 字符串，再算一遍拼 `DiagnosticPoint` 并手填 `complete: bool`），且高度依赖自由文本二元组 `ConditionFailedPoint`（100 处）；跨包 `EvidenceSource.locator` 仍为 `str`（混装 JSON、旧路径串及视觉求值字段），批次归并依赖 `"batch:"` 字符串前缀。
4. **两条旁路脱离类型闭环 & 线上未反哺规则 SOP**：Deep Review 改判（`corrected`）与人工事实确认（`BooleanFactEvaluation` 复算为 `NG`）均丢失结构化诊断点；`RuleUnderspecifiedPoint` 全仓 0 使用，线上遇到的条文歧义未能结构化沉淀给离线规则澄清流程。
5. **下游投影分裂与正则兜底**：`diagnostic_actions.py` 与 `opinion_sheet.py` 各写一套文案拼装，且 `opinion_sheet.py` 用约 90 行中文正则（`_Basis.first()`）硬切条文首句来兜底无点 `NG`。

## 本次裁定

1. **端到端强类型坐标与显式归并作用域。**
   - `EvidenceSource` 直接持有 `file_version_id: str`、`kind: Literal["structure", "visual"]`、`locator: Locator`（`ExcelCell | ExcelRange | WordParagraph | WordCell | PdfPage | PdfBlock | PdfCell | FileSpan`）与 `excerpt: str = ""`，消除跨层 `json.dumps` / `json.loads` 往返与旧式 `file:...;page:N` 字符串。
   - 视觉读取的求值状态保留在内存观察结果中，不再塞入 `locator` 字符串，删除黑名单清洗逻辑。
   - 归并作用域采用显式枚举 `merge_scope: Literal["clause", "file", "batch"] = "clause"`，废除 `"batch:"` 字符串前缀。

2. **零业务赋值的三元 Fact IR（Valuation-Free IR）与四类版式提取算子。**
   - **物理观察三态 `RawFact[T]`**：只表达原件物理与读取认知事实，**严禁在读取和 IR 层内置占位符或空白判据**：
     - `Read(raw: T, source: EvidenceSource, label_source: EvidenceSource | None = None)`（即使单元格为 `""`、`"/"`、`"0"` 或 `"待定"`，也如实记为 `Read`）；
     - `MissingSlot(searched: ReadScope)`（在已完整读取的区域内确认不存在该列或标签）；
     - `Unread(reason: str, source: EvidenceSource | None = None)`（未求值公式 `#REF!`、双分辨率转写冲突 `〔看不清〕`、截断或图像不可辨）。
     - `""`、`"/"`、`"NA"`、`"待定"` 究竟算空值、豁免合规还是通过附提醒，完全由条款层谓词参数决定。
   - **量纲与规格 `Quantity` / `Spec`（`quantity_ir`）**：全客户统一的物理量纲、单位换算与公差分量（`.components()`）/ 闭区间（`.bounds()`）代数。
   - **显式覆盖回执 `ReadScope`**：携带 `total`、`checked`、`unread: tuple[UnreadGap, ...]` 与 `empty_basis: str | None`，淘汰隐藏可变计数器 `RuleContext` 与 `GuardStop` 异常控制流。
   - **四类声明式版式提取算子**：在 `audit/tools/` 提供跨客户复用的纯函数提取器——工作表正反词选择（`select_sheets`）、方向/内联前缀标签绑定（`bind_fields`）、带合并继承与终止词的明细行扫描（`scan_detail_rows`）、文本符号+邻格+视觉复选框双模态读取（`observe_checkbox`），消除各客户重复手写表格扫描循环。

3. **携带证明的裁决代数（`ClauseProof`）与 `4 Defect × 3 Gap` 正交分类。**
   - 条款函数不再手填 `status`、不再手拼 `reason`、不再暴露 `diagnostic_complete: bool`；统一返回 `ClauseProof(outcomes: tuple[PointOutcome, ...], notes: tuple[str, ...] = ())`（`notes` 仅承载条文规定的非阻塞提醒）：
     - `Met(witnesses: NonEmpty[EvidenceSource])`
     - `NotApplicable(basis: str, witnesses: tuple[EvidenceSource, ...] = ())`
     - `Violated(defect: Defect)`
     - `Undetermined(gap: Gap)`
   - **`status` 为 `ClauseProof` 的唯一数学导出属性**：含 `Violated` 为 `NG`；否则含 `Undetermined` 为 `UNABLE`；否则全 `NotApplicable` 为 `NA`；否则含 `Met` 为 `PASS`；空要点集判为检查程序缺陷 `ERR`。删除 `diagnostic_complete`、`diagnostic_rejected` 与 `unproven_pass` 旁路补丁。
   - **正交收敛为 4 类供应商缺陷 `Defect`（必归供应商整改）与 3 类认知/语义缺口 `Gap`（绝不派给供应商）**：
     - `SupplyDefect`：`missing`（已核批次缺所需文件）| `wrong_part`（对端件号不符，带实际件号原件锚点）；
     - `TargetDefect`：当前受审文件内有唯一权威修改位置 `source`，携带可验算期待谓词 `expect: NonEmpty(blank_tokens) | InSet(allowed) | InBounds(lower, upper, unit) | Equals(authority_value, authority_source, authority_role)` 及 `rule_quote`；
     - `ConflictDefect`：双端均无权威改写权的对称冲突 `left != right`，强制至少两处不同原件坐标；
     - `ScopeDefect`：无单一单元格修改目标的区域级违反（如缺特定工序节点、多选一备选全部落空），**强制持有 `unread` 为空的完备 `ReadScope`**。
     - `UnreadGap`：原件取证受限（未读清/未覆盖），可选绑定 `FactQuestion(when_false=Defect)`；
     - `RuleGap`：原件事实已读清（附已读 `EvidenceSource`），但条文存在歧义、未定义或明文移交客户工程裁定，携带 `rule_quote` 与待裁定问题——线上进入 SQE 核对项，线下可直通 `audit-context`（`clause-check` / `alias`）生成澄清候选；
     - `BlockedGap`：受同轮直接前提检查点阻塞。

4. **统一的宿主证明核验器（`ProofChecker`）覆盖全部结论来源。**
   - 无论 `ClauseProof` 来自 Python `@clause` 检查程序、Deep Review `corrected` 改判，还是人工事实确认（`BooleanFactEvaluation` 在回答为 `False` 时激活预冻结的 `when_false: Defect`），宿主 `checker_core` 均运行同一套 `ProofChecker`：
     1. 所有 `EvidenceSource.file_version_id` 属于本轮冻结输入、坐标符合 `Locator` 规范，结构型 `excerpt` 与冻结原件该位置原文一致；
     2. 所有 `rule_quote` 为本轮冻结条文原文的子串；
     3. `TargetDefect` / `ConflictDefect` / `SupplyDefect.wrong_part` 的操作数在数学上确实违反所声明的谓词，`ScopeDefect` 的 `ReadScope.unread` 确实为空。
   - 检查程序产出的证明未通过核验时，宿主直接判为 `ERR`（`execution_failed`）；Deep Review `corrected` 缺少证明要点或任一点核验不过时，一律标为 `rejected` 并保留检查程序原判。

5. **全客户 53 个叶子统一为单文件 `@clause`，保留并完整迁移蔚来 `N06`–`N17`。**
   - UAES `U01`–`U19`（19 叶子，63 条）、理想 `L01`–`L17`（17 叶子，91 条）、蔚来 `N01`–`N17`（全 17 叶子，100 条，`N06`–`N17` 保留可执行代码并完整迁入新体系）全部收敛为单文件 `checker.py` + `@clause` 纯函数。
   - 现网在途的旧 `checker:create_audit` 任务排空后，物理删除全部 `resources.py`、`standard_library.py`、`AgentAudit`、`BaseAgent`、`ExcelAgent`、`engine/rule_engine/resources/doc01..doc16` 及无消费者的 `checker_tools.py` / `document_tools.py` / `values.py`。

6. **单一动作投影与四端同构，删除条文首句正则剥离。**
   - 新轮次标记 `diagnostic_schema_version = "2"`：`reason` 与 `ProjectedAction(point_id, kind, action_kind, obligation_key, problem, fix, instruction, sources)` 均作为纯函数从经核验的 `ClauseProof` 单源生成。
   - Web、PDF 报告、飞书项目（`opinion_sheet` 及节点控件）与 MCP 四端共用同一份 `ProjectedAction` 投影，消除 PDF 与飞书项目降级策略不一致。
   - 删除 `opinion_sheet.py` 中约 90 行切条文首句的正则解析器 `_Basis.first()`。历史已入库的 Schema v1 及更早轮次不回填（INV-13）：已写回飞书项目的轮次读冻结 `payload.sheet`，其余历史无结构只读记录仅展示原 `suggestions` 与静态 `GENERIC_FIX`。

## 不采用的做法

- **在读取层或 IR 层预判“什么是空值/占位符”。** 同一符号在不同条款或工序行具有相反语义，IR 只记录物理 `Read(raw)`，判空归条款谓词。
- **保留 `Verdict(status, reason, diagnostic_points)` 分离结构或手填 `complete: bool`。** 分离结构必然滋生无点 `NG` 与文案漂移，改为由 `ClauseProof` 证明树唯一导出。
- **平铺十余种细碎 `DiagnosticPoint` 或用自由文本 `ConditionFailedPoint` 兜底一切。** 收敛为正交的 `4 Defect × 3 Gap`，把单点权威期望收进 `TargetDefect.expect` 可验算谓词。
- **自建外部 DSL 语法或 AST 解释器。** 规则组合仍用普通 Python 与强类型函数表达，不造新语言或第二套运行器。
- **删除蔚来 `N06`–`N17` 可执行叶子，或保留 `ExcelAgent` 兼容层。** 53 个叶子全量迁入 `@clause`，在途旧任务排空后旧工厂栈整块物理移除。

## 同步更新的领域文档

实施对应 Issue 时同步修订以下文档，不留过时约束：
- [根目录 README](../../README.md)（完整阐述项目背景、三项核心承诺、形式化证明语义、规则演进闭环与三条检查路线分工）
- [审核细则](../audit.md)（更新 `ClauseProof` 证明核验门禁、`4 Defect × 3 Gap` 责任分流、Deep 改判带证明核验及删除条款首句兜底描述）
- [检查程序规范](../../packages/audit/README.md)（删除工厂入口 / `resources.py` / `ExcelAgent` 章节；更新零赋值 Fact IR、四类版式算子与 `ClauseProof` 写法）
- [检查工具](../../packages/audit/src/audit/tools/README.md)（更新 `RawFact`、`ReadScope`、四类版式提取算子与证明组合子清单）
- [深度复核规范](../../packages/agent/src/agent/deep_agent/AGENTS.md)（更新 `corrected` 输出契约，要求提交经 `ProofChecker` 逐字核验的证明要点）

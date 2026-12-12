# audit：检查程序怎么写

新增或修改一个客户的检查程序时按本页做。条文从哪里来、怎么试跑见 [docs/rules.md](../../docs/rules.md)；哪些文件受保护见仓库根目录 [AGENTS.md](../../AGENTS.md)。

## 条文、登记处与叶子

- **条文**只有一个来源：客户的规则主线（`assets/<客户>/rulebook/` 最高版本最高的 `m<N>`，有 `工作稿/条文/` 用它，否则用 `m<N>/条文/`；解析只在 `scripts/compile_preset_rules.py` 的 `rulebook_source`）。每条的 `id`、`category`、`rule_to_check`、`priority`、`type_of_rule` 都在条文文件里；`severity` 仅在有定级时填写。`python -m scripts.compile_preset_rules` 把它们编译进随包发布的 `src/audit/preset_rules.json`，CI 用 `--check` 防漂移。
- **登记处** [`src/audit/customer_leaves.py`](src/audit/customer_leaves.py)：每个客户有哪些叶子、每个叶子的文件类型代码、层级、标题、读哪个条文文件、关联哪些叶子（`related`），以及还没有程序的条款（`unchecked`）。
- **叶子**统一只有单文件 `src/audit/checkers/<公司>/<叶子>/checker.py`。程序检查哪几条只由它自己通过 `@clause("<条款ID>")` 登记（如 `@clause("CP:5")`、`@clause("L08:1")`、`@clause("N03:1")`）。加载时由登记处和编译产物合成 Suite 的 `rules.json`，再附上程序登记得出的 `checker_binding`（所有客户统一直接绑定 `Clause` 入口，禁止 `resources.py` 或工厂入口）。
- 同步由加载器守住：程序不能登记条文里没有的条款号；条文里的每条要么有 `@clause` 程序，要么在登记处列为 `unchecked`（审核里显示暂未检查）。改条文时同步核对程序是否仍适用；从仓库到实际生效须按[部署标准](../../docs/rules.md#部署标准)读回，不能用加载成功代替。

## 检查程序的验收目标

新增、修改或转正检查程序时，按以下目标验收。适用于所有客户和文件类型，不改变条款原意。

- **换原件、换版式仍能检查。** 用原件内容识别文档类型、表格和字段，不依赖样本文件名、固定位置或某一份模板。任何未读完的范围都不能当成已经核对。
- **按字段含义取值，按条款比较。** 从条款要求的文件和字段读取事实；跨文件的值只用于条款明确要求的比对，不替原件补值。只做条款允许的归一化；需要换算时，单位须有原件依据。角色不明、值冲突或单位不明时，不选一个能通过的值。 比对关联表时，件号和明细取自同一张已定位的原表。冻结角色未定时可用条款认可的原件表名辨认，仍无法区分的资料进入核对项。
- **每个结论都能回到原件核对。** 程序按条款判定，模型只负责读取。证据说明来自哪份文件、哪一页或哪张表的哪一处，以及实际读到了什么。读不到不等于原件缺失；各结论的含义见[审核术语](../../docs/audit.md#术语)。原件已证实的独立不符合，不因其他证据不足而抹掉。

验收至少用不同的原件或版式验证受影响的能力。涉及识别时，要从识别入口验证，不能预先指定类型。参考判定只用于事后比较差异，不作为运行输入；不能为提高样本一致率加入例外。

取证按[读取与验收](../../.agents/skills/audit-checker-optimization/references/evidence.md)：以能否正确、可回查地读取原件为准。用原生结构或模型都可以；没读全不猜值、不报缺项。

### 检查器应交出什么诊断（`ClauseProof`）

按[审核诊断与整改反馈](../../docs/audit.md#审核诊断与整改反馈)验收：所有客户的 `@clause` 函数统一从零赋值读取事实（[`RawFact` / 版式提取算子](src/audit/tools/README.md)）返回 [`ClauseProof`](src/audit/proofs.py)（或附带转换回执的 `PreparedProof`），涵盖四类供应商缺陷（`SupplyDefect`、`TargetDefect`、`ConflictDefect`、`ScopeDefect`）与三类证据缺口（`UnreadGap`、`RuleGap`、`BlockedGap`）。宿主 `ProofChecker` 对照冻结原件与冻结条文逐项核验原件摘录、条文引文与比较谓词，未能提供有效 `ClauseProof` 的非 `ERR` 执行结果一律由宿主判为 `ERR`（`execution_failed`）；核验通过后由 `documents.diagnostic_actions` 一次投影到四端。

- **冲突指出两端，权威指出方向。** 条文指定权威来源（如图纸或批准件）时用 `TargetDefect(..., expect=EqualsExpect(...))`；条文没有指定哪一端为准时用 `ConflictDefect` 并列两端，请核实，不建议把一端改成另一端，更不改实测值。复用强类型 [`EvidenceSource` 与 `Locator`](src/audit/models.py)。
- **读不全与确实缺失分开。** 只把原件已证实的问题交供应商整改。未读用 `UnreadGap`，等待前置条款用 `BlockedGap`。`RuleGap` 按冻结条文区分两种后续动作。条文明定人工核对本件时用 `review`，SQE 取得原件位置与核对问题。条文缺少判准时用 `clarify`，由规则负责人澄清。缺件与错件用 `SupplyDefect(mode="missing" | "wrong_part")`，区域缺项用 `ScopeDefect`，附上覆盖该区域的完整 `ReadScope` 和原件位置。例如理想 L16 的频率格有未计算公式时，报告标出原格待核实。另一行明写的错误频率仍有独立的整改项。关联表读不全时，缺口指向该关联表。独立缺陷照报，不因同表、同位置或理由相似就认作同一原因。 UAES 控制计划要求采购件质量计划含 PGQP1 表。整份计划未交时要求补件。已提交计划并查实缺表时，整改指向该计划内查过的工作表。
- **规则产生类型化证明。** 读取层只返回零赋值的 `Read` / `MissingSlot` / `Unread` 与 `ReadScope`（`""`、`"/"`、`0`、`False` 均按原样保留，不在提取层判空）；空白策略、允许集合、上下界或相等关系在条款层经 `check_non_empty` / `check_in_set` / `check_in_bounds` / `check_equals` 及 `proof_all` / `proof_any` 组合为 `ClauseProof`。析取由任一满足的分支证明通过。若分支有字段或关系判准，宿主按保存的分支重新求值。已有反例的分支即使另有未读项，也可以排除。全部备选都已排除才生成一项整改。仍有可能满足的备选、或备选查找范围不完整时，保留缺口。
- **先声明每项必须存在的对象。** 对多个彼此独立的存在性要求，使用 `@clause(read=..., obligations=SearchCriterion(...))`。读取函数只返回 `SearchFacts`。每个 `SearchHit` 对应一个要求和一处原件，同一处可以证明多个要求。未命中时，只有给出 `ClosedSearch` 中查完的范围和每一项缺失事实，才能生成对应的缺陷。范围未读完时须说明缺口。理想 L03:5 的三个阶段分别找图片。PDF 取文字所在原页，普通工作表取同表图片，逐项表格还须核实图片列和项目行。UAES PFD:4 由宿主从本轮表格、页面和关联说明重新选取节点。图形连接用 `DiagramPage` 保留实际观察页、起点、终点和区域，宿主核对关系与出处，不重复调用模型。模型对图像内容的识读仍需用原件检验。
- **模型只能提供输入事实。** 文本操作由 `audit.tools.text.read_facts` 用同一输出类型生成请求并核验返回内容。读取函数核对原文、行号、角色和覆盖。图像转写按声明的 JSON Schema 校验，按范围读取的视觉字段须核对观察范围及来源。未读、读不清、已查明不存在和技术故障分别处理。模型不能填写判准、判定或整改。
- **字段判准由条款声明。** 在叶子用 `@clause(field_criteria=...)` 声明字段判准。数值字段用同一份 `BoundsCriterion` 调用 `check_scalar`。理想 L02:6 用同一份 `InSetExpect` 检查每个编号行的“实际试验结果”。本条只允许忽略空格，所以“合 格”通过，“合格：”在该行产生整改。宿主核对检查程序绑定的字段、原件位置和判准。PDF 字段可定位到原格或四边确定的文字区域。`Read.inline_label` 指定同一原件位置内的取值方式。字段名可定位同行值，`FollowingLine` 可定位条款指定的下一行。普通审核和深度复核都从该位置重读完整字段值。理想 L15:3 和蔚来 N15:3 用 `DeadlineCriterion` 检查原格内的每个日期。宿主用本次执行时刻绑定判准，理想按审核日比较，蔚来按审核时刻比较。按报告类型生效的阈值用 `ConditionalCriterion`，保留适用条文。蔚来 N01 的公差、中性值和极差来自本行的原件操作数，宿主按冻结公式重算。理想 L07:6/7 和蔚来 N02:4/5 的 PFMEA 评分也由宿主重算。两家条款各自选定分值写法。分值是否填写与能否计算极值是同一字段的两项义务。说明可读时，严重度取同一行各维度的最大值，探测度取各措施的最小值。
- **逐行条件和备选字段。** `RowPresence` 表达条件成立时至少填写一列。已证实条件不成立，或已有一个必填项的有效见证，均可证明该行满足要求。只有条件确实成立且所有备选项都已核实为空，才可判缺陷。其余情况保留未决。若条文要求原件错误值转人工，先记录该项未决。
- **先定检查范围，再定每个对象的判准。** `FilledGrid` 按原件位置检查各组的独立读数。理想 `L05:3` 要求每张符合条件的工作表都填满，蔚来 `N09:3` 要求至少有一张单独填满。合并格只计一次，禁止跨表补齐。找不到适用表时须交付查找依据。勾选用 `Marked` 明确允许的符号，并保留选项标签和对应位置。
- **区分原值和显示精度。** `DecimalPlaces` 声明检查数值单元格还是原件印出的数字。宿主按原件和实际采用的数字格式重选，不能从展示字符串猜测补零。互斥选项用 `ExactlyOne`。两项已选即可证明违反，只有一项已选但其他项未读清时仍须待核。
- **固定表单和逐行字段。** 表头用 `FormFields` 声明每个必填角色及其判准。逐行字段各有判准时用 `RowFields`。普通审核和证明核验使用同一个选择器，按原件重选角色和适用行。问题清单只核对有问题描述的行。理想按审核日、蔚来按审核时刻绑定期限。无法读取的行键保留原件位置，不能当成空行跳过。
- **逐行条款先验证应查哪些行。** `select_column_rows` 按原件行标识、合并区域、终止条件及豁免项选行。`check_each` 从所选事实逐项推导检查点并核对顺序、身份及原件位置。仅当条文允许没有适用行，且已完整查验范围并记录空集依据时，才可由空集证明通过。理想 L06、蔚来 N10 用 `EachCriterion` 声明阶段列和每种必查控制图。框架为每个对象调用选择器，从 `SelectedFields` 生成检查点。缺图、缺列或行标识无法读取时须保留范围证据或未决原因。宿主从 Excel、Word 或 PDF 原件重选对象，核对完整检查点和结构性结论。PDF 按本轮原件和文件类型复用宿主自己的转换结果，并核验回指原件的位置。多列共用行范围时，用 `EachRow` 声明行键、必查列、判准及可选的 `when` 条件。框架一次读取所有列，从 `SelectedRows` 生成每个适用单元格的检查点。排除一行也需要行键和条件证据。行键或条件未读时保留未决。同行起止日期用 `RowDateOrder` 指定两列及是否允许同日。两端都要读到有效日期，才能比较先后。理想 L17:1 和蔚来 N17:1 共用项目行选择器，整格匹配豁免值，项目名未读时保留缺口。普通明细表用 `scan_detail_rows` 的 `stop_tokens` 或 `stop_after_empty` 声明条文规定的边界。未读行不能计为空行。整表范围不全用 `IncompleteTable` 表示，显示文案不参与控制流。选择器本身的适用条件仍需用冻结条文与反例检验。理想 L04:4 的注册回归覆盖合法零件号含 `PARTNO`、供应商名称含“备注：”和同一工作簿有第二张主表三种输入。三者都须检查对应行的“完成 PPAP”格。[条款与行选择](src/audit/checkers/li/L04/checker.py) · [回归样本](tests/test_li_proofs_shard_a.py)
- **维护一条真实规则。** 理想 L06:1 的 [P 阶段条文](../../assets/li/rulebook/v0.0/m1/条文/L06.json) 接受原值 NA，数值须严格大于 1.33。[检查程序](src/audit/checkers/li/L06/checker.py) 为每个适用工序绑定结果格。[边界样本](tests/test_li_proofs_shard_a.py) 验证 1.50 通过、1.33 不符合、“待定”产生带原值的整改点、未读清保留缺口。客户更改要求时，按[规则 SOP](../../docs/rules.md) 发布新修订及其配套程序。
- **同一字段在不同客户条款下可以有不同含义。** 保证书签字栏里只键入姓名时，理想 L17:5 接受该栏的签字内容，蔚来 N17:5 要求手写签名或签名图片。两条规则都单独核对章的位置。修改这条要求时，在客户程序里改保证书的条款配置，用同一份仅含键入姓名和公司章的原件分别验证两家结果。
- **跨来源的相等由条款定义。** 文本标识保留原文差别。理想 L07:2 和蔚来 N02:2 用 `EqualsExpect(comparison="calendar_day")` 比较日历日，权威值取自变更履历，证明保留两端原件的日期写法。`RelationCriterion` 声明两端的角色、哪一端是本次受审文件及比较方法。在 `@clause` 的 `field_criteria` 中按左端角色登记同一声明，用它的 `checkpoint` 绑定两端原值和位置。条款返回时，已执行的比较都要出现在证明树中。UAES `IR:4` 用 `quantity_ir` 比较同号气泡和报告中的完整尺寸与公差，`left_inline_label` 从图纸转写中取该气泡号的完整标注。蔚来 `N03:10` 取控制计划与特殊特性清单两端的完整字段，按条文忽略指定的书写差异，再判断一端是否包含另一端。同一特性出现多次时逐行比较。UAES `MSPEC:1` 分别比较材料牌号与执行标准。查到一项冲突时，其他已发现的冲突与未读项仍须各自交代。深度复核沿用普通审核冻结的操作数和比较方法。
- **核验的范围。** 字段与关系检查点让宿主独立核对已声明的谓词、来源和操作数。其余业务条件仍由冻结的 Python 条款求值，宿主核对证明结构、引文与原件证据。检查程序是否忠实表达了客户原文，须用能区分正确与错误判法的冻结样本验证。
- **诊断写给改的人看。** `ScopeDefect` 的 `observation` 只用一句短话写原件上是什么（“没有受控章”“所有工序都没有关键工序标记”），不写 PPAP 怎么查的（已逐页查看、已读完、目视识读）、不写保留语（请对照原件核实、请人工复核），不写位置（位置来自 `sources`），不写转换后的表名、单元格坐标、内部编号。`requirement` 写改好后原件应是什么样，条文列举了可接受的写法就照条文列出，不写成名词或 PPAP 的做法。
- **批次级的同一件事写明 `merge_scope`。** 取值 `"clause"`（默认）、`"file"`、`"batch"`，不靠 `point_id` 或 `field` 的字符串前缀。诊断点的 `merge_scope` 为 `"file"` 或 `"batch"` 时，整改义务不带条款号（见 `documents.diagnostic_actions`），同一文件里几个条款报的同一个点合成一处；事实问句（`FactQuestion`）的 `merge_scope` 为 `"batch"` 时，几份文件就同一条款问的一字不差的同一句只问一次，不论各自放在哪个位置（见 `product.opinion_sheet`）。只在各条款或各文件说的是同一批文件、一字不差的同一件事时用（例如本批各文件写的是哪个零件号）；只属于本条款或本文件的点和问句保持默认 `"clause"`，改成别的会被跨条款或跨文件合并。非法取值的诊断点会被丢弃。
- **测试整改，不只测状态。** 用同一条款构造三步：原件能定位缺陷；相似外观但证据不足时不指错修改处；只修已定位的问题再跑，相关提示消失或转为可复核，另一个独立缺陷仍在。断言来源、值和受影响的检查，不锁死整段中文文案。

## 全客户统一的 `@clause`、多载体读取与证明组合

在 `checkers/<公司>/<叶子>/checker.py` 按条款号找 `@clause`。叶子只负责声明 `@clause` 条款与组合判定，不直接导入 `fitz`、`openpyxl`、`xlrd`、`zipfile` 或 `documents.ai`；格式打开、坐标回映与共享读取放在 `audit.tools`（如 `carrier_proofs.open_carrier_workbook`、`layout_extractors`）和本公司 `src/audit/checker_lib/<公司>/` 下（公司实现互不跨引）。理想与蔚来用 `clause_rule_text` 读取本轮检查点的冻结条文。单文件运行时读取随包发布的客户预设。

维护单条规则时，可以直接传入本地原件，不用构建审核任务：

```python
from pathlib import Path
from audit.checkers.uaes.U13.checker import clause_1

result = clause_1(Path("样品照片.jpg"))
print(result.status, result.suggestions, result.proof)
```

改一条规则只从条款入口开始读；按需要再查它引用的提取算子和共享读取模块：

1. **多载体与版式提取：原件上要找什么、如何取证。**
   - 理想、蔚来及通用多载体表格通过 [`open_carrier_workbook`](src/audit/tools/carrier_proofs.py) 统一打开 `.xlsx` / `.xls` / `.xlsm` / `.pdf` / `.docx`，配合 [`select_sheets`、`bind_fields`、`scan_detail_rows`、`observe_checkbox`](src/audit/tools/layout_extractors.py) 提取零赋值 `RawFact` 并自动回映到原件真实坐标（PDF 页区、Word 单元格/段落、Excel 单元格）。
   - UAES 专用表区也可复用 [UAES 资源声明](src/audit/checker_lib/uaes/resources/) 与 [`Table → Sheet → Section → Row`](src/audit/engine/rule_engine/fluent.py)。资源只描述表、区、字段角色和定位别名，不存阈值、适用条件或条款映射。
2. **Audit IR 与证明代数：什么算满足。** 用 `audit.tools.audit_ir`（`check_non_empty`、`check_in_set`、`check_in_bounds`、`check_equals`）、`audit.tools.quantity_ir`（跨客户物理量纲与单边规格解析）及 `audit.proofs`（`Met`、`NotApplicable`、`Violated`、`Undetermined`、`proof_all`、`proof_any`）在条款层组合 `ClauseProof`。状态 `status` 和说明 `suggestions` 由 `ClauseProof` 确定性导出。

| 层 | 输入与输出 | 不做什么 |
|---|---|---|
| 版式与资源声明 | 页签锚点、标签别名、字段角色、表头单位列、PDF 版式配置 | 不写阈值、合格条件或条款映射 |
| 零赋值提取层 | 原件/区域 → `Read` / `MissingSlot` / `Unread`、原件坐标与 `ReadScope` | 不在提取层把 `""` 或 `"/"` 判为空，不跨文件补值 |
| Audit IR | 已定位的事实 → 可比较的标识、量值、规格和覆盖状态；保留原文 | 不知道客户名、条款号、PASS/NG 或报告文案 |
| 条款证明层（`@clause`） | 按冻结条文组合谓词、跨文件关联、量词和例外 → `ClauseProof` | 不直接读底层文件格式，不让模型决定合格 |
| 宿主核验与投影 | `ProofChecker` 核对原件摘录与条文引文 → `diagnostic_actions` 四端整改动作 | 不从自由文本反推字段，不为展示重判或抹掉独立缺陷 |

共享库维护约定：
- `src/audit/checker_lib/<公司>/` 只保留已安装叶子正在使用的共享读取与证明构建辅助，被替换的实现连同其专属测试一并删除，不为假想消费者保留兼容层。
- 模块名、函数名和注释里不写版本号或修订号（`v1`、`R4` 等），直接表达文件类型与检查职责。

## 候选与转正

- 候选叶子放在 `assets/<客户>/rulebook/<版本>/candidates/m<修订>/<公司>/<叶子>/checker.py`，和对应正式叶子同形，条文同样取规则主线。用 `corpus_contracts.candidate_run` 试跑，见 [检查程序试跑与参考](../../docs/rules.md#检查程序试跑与参考)。
- 候选需要新增或修改共享库逻辑时，放在单独的模块里，不破坏正式叶子正在使用的函数。
- 转正：把验证过的候选替换进对应客户正式目录并清理临时模块。仓库变更不是上线回执，部署以[仓库标准和读回](../../docs/rules.md#部署标准)为准。

## 测试

- 叶子的单文件结构、导入边界和条款登记由 `packages/audit/tests/test_predefined_checker_directory.py` 与 `packages/audit/tests/test_import_lint.py` 检查。改完叶子或条文先跑 `uv run --no-sync python -m scripts.compile_preset_rules`（改条文后重编，CI 用 `--check`），再跑上述门禁测试。
- 判定方法用真实样本与 `ProofChecker` 测，契约与回归测试放在 `tests/corpus/`。叶子由 `audit.standard_suites._load_leaf` 读出，再交给 `agent.execution.audit_runtime.run_audit` 按产品路径执行并经宿主 `ProofChecker` 核验。
- 只跑受影响的测试。

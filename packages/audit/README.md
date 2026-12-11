# audit：检查程序怎么写

新增或修改一个客户的检查程序时按本页做。条文从哪里来、怎么试跑见 [docs/rules.md](../../docs/rules.md)；哪些文件受保护见仓库根目录 [AGENTS.md](../../AGENTS.md)。

## 条文、登记处与叶子

- **条文**只有一个来源：客户的规则主线（`assets/<客户>/rulebook/` 最高版本最高的 `m<N>`，有 `工作稿/条文/` 用它，否则用 `m<N>/条文/`；解析只在 `scripts/compile_preset_rules.py` 的 `rulebook_source`）。每条的 `id`、`category`、`rule_to_check`、`priority`、`type_of_rule` 都在条文文件里；`severity` 仅在有定级时填写。`python -m scripts.compile_preset_rules` 把它们编译进随包发布的 `src/audit/preset_rules.json`，CI 用 `--check` 防漂移。
- **登记处** [`src/audit/customer_leaves.py`](src/audit/customer_leaves.py)：每个客户有哪些叶子、每个叶子的文件类型代码、层级、标题、读哪个条文文件、关联哪些叶子（`related`），以及还没有程序的条款（`unchecked`）。
- **叶子**只有程序：`checker.py`（UAES）或 `checker.py` + `resources.py`（工厂入口）。程序检查哪几条只由它自己登记：`@clause("CP:5")`，或 `resources.py` 的 `methods`。加载时由登记处和编译产物合成 Suite 的 `rules.json`（格式不变），再附上程序登记得出的 `checker_binding`。
- 同步由加载器守住：程序不能登记条文里没有的条款号；条文里的每条要么有程序，要么在登记处列为 `unchecked`（审核里显示暂未检查）。改条文时同步核对程序是否仍适用；从仓库到实际生效须按[部署标准](../../docs/rules.md#部署标准)读回，不能用加载成功代替。

## 检查程序的验收目标

新增、修改或转正检查程序时，按以下目标验收。适用于所有客户和文件类型，不改变条款原意。

- **换原件、换版式仍能检查。** 用原件内容识别文档类型、表格和字段，不依赖样本文件名、固定位置或某一份模板。任何未读完的范围都不能当成已经核对。
- **按字段含义取值，按条款比较。** 从条款要求的文件和字段读取事实；跨文件的值只用于条款明确要求的比对，不替原件补值。只做条款允许的归一化；需要换算时，单位须有原件依据。角色不明、值冲突或单位不明时，不选一个能通过的值。
- **每个结论都能回到原件核对。** 程序按条款判定，模型只负责读取。证据说明来自哪份文件、哪一页或哪张表的哪一处，以及实际读到了什么。读不到不等于原件缺失；各结论的含义见[审核术语](../../docs/audit.md#术语)。原件已证实的独立不符合，不因其他证据不足而抹掉。

验收至少用不同的原件或版式验证受影响的能力。涉及识别时，要从识别入口验证，不能预先指定类型。参考判定只用于事后比较差异，不作为运行输入；不能为提高样本一致率加入例外。

取证按[读取与验收](../../.agents/skills/audit-checker-optimization/references/evidence.md)：以能否正确、可回查地读取原件为准。用原生结构或模型都可以；没读全不猜值、不报缺项。

### 检查器应交出什么诊断

按[审核诊断与整改反馈](../../docs/audit.md#审核诊断与整改反馈)验收：检查器提供能复核的事实，报告据此解释；不要让报告从报错文案反推原因。新写的 `@clause` 直接从零赋值读取事实（[`RawFact` / 版式提取算子](src/audit/tools/README.md)）返回 [`ClauseProof`](src/audit/proofs.py)（四类供应商缺陷 `SupplyDefect`、`TargetDefect`、`ConflictDefect`、`ScopeDefect` 与三类证据缺口 `UnreadGap`、`RuleGap`、`BlockedGap`），由宿主 `ProofChecker` 逐项核对原件摘录、条文引文与比较谓词，再由 `documents.diagnostic_actions` 一次投影到四端；现有未迁移条款的 v1 `DiagnosticPoint` 在迁移完成前继续受同等宿主冻结保护。

- **冲突指出两端，权威指出方向。** 条文指定权威来源（如图纸或批准件）时用 `TargetDefect(..., expect=EqualsExpect(...))`；条文没有指定哪一端为准时用 `ConflictDefect` 并列两端，请核实，不建议把一端改成另一端，更不改实测值。复用强类型 [`EvidenceSource` 与 `Locator`](src/audit/models.py)。
- **读不全与确实缺失分开。** 只把原件已证实的问题交供应商整改。未读用 `UnreadGap`、条文缺定义用 `RuleGap`、等待前置条款用 `BlockedGap`；缺件与错件用 `SupplyDefect(mode="missing" | "wrong_part")`，区域缺项用绑定了完整 `ReadScope` 的 `ScopeDefect`。独立缺陷照报，不因同表、同位置或理由相似就认作同一原因。
- **规则产生类型化证明。** 读取层只返回零赋值的 `Read` / `MissingSlot` / `Unread` 与 `ReadScope`（`""`、`"/"`、`0`、`False` 均按原样保留，不在提取层判空）；空白策略、允许集合、上下界或相等关系在条款层经 `check_non_empty` / `check_in_set` / `check_in_bounds` / `check_equals` 及 `proof_all` / `proof_any` 组合为 `ClauseProof`。析取分支任一未读完时只出 `UNABLE`，不伪造 `ScopeDefect`。
- **诊断写给改的人看。** `condition_failure` 的 `observation` 只用一句短话写原件上是什么（“没有受控章”“所有工序都没有关键工序标记”），不写 PPAP 怎么查的（已逐页查看、已读完、目视识读）、不写保留语（请对照原件核实、请人工复核），不写位置（位置来自 `sources`），不写转换后的表名、单元格坐标、内部编号。`requirement` 写改好后原件应是什么样，条文列举了可接受的写法就照条文列出（“盖受控章，章内文字清晰可辨”“写成不合格品处理、返工返修、隔离、报废、偏差处理中任一种”），不写成名词或 PPAP 的做法。过程、范围和把握放在判定理由里，供报告和 SQE 看；改写诊断时不改判定和理由。
- **批次级的同一件事写明 `merge_scope`。** 取值 `"clause"`（默认）、`"file"`、`"batch"`，不靠 `point_id` 或 `field` 的字符串前缀。诊断点的 `merge_scope` 为 `"file"` 或 `"batch"` 时，整改义务不带条款号（见 `documents.diagnostic_actions`），同一文件里几个条款报的同一个点合成一处；事实问句（`FactQuestion`）的 `merge_scope` 为 `"batch"` 时，几份文件就同一条款问的一字不差的同一句只问一次，不论各自放在哪个位置（见 `product.opinion_sheet`）。只在各条款或各文件说的是同一批文件、一字不差的同一件事时用（例如本批各文件写的是哪个零件号）；只属于本条款或本文件的点和问句保持默认 `"clause"`，改成别的会被跨条款或跨文件合并。非法取值的诊断点会被丢弃。
- **测试整改，不只测状态。** 用同一条款构造三步：原件能定位缺陷；相似外观但证据不足时不指错修改处；只修已定位的问题再跑，相关提示消失或转为可复核，另一个独立缺陷仍在。断言来源、值和受影响的检查，不锁死整段中文文案。

## UAES：资源声明、Fluent 取证、规则组合

在 `checkers/uaes/<叶子>/checker.py` 按条款号找 `@clause`。这一层用普通 Python 表达条文：从哪个范围取哪个字段、比较什么、什么条件适用、读不到时怎么处理。用 `ok`、`ng`、`unable` 或 `na` 返回判定、理由和原件依据。叶子只有 `checker.py`；编号只在 `@clause` 登记，条文在规则主线，不另做方法映射。

维护单条规则时，可以直接传入本地原件，不用构建审核任务：

```python
from pathlib import Path
from audit.checkers.uaes.U13.checker import clause_1

result = clause_1(Path("样品照片.jpg"))
print(result.status, result.suggestions, result.evidence)
```

改一条规则只从条款入口开始读；按需要再查它引用的资源和操作。

1. **资源 DSL：原件上要找什么。** 用 [UAES 资源声明](src/audit/checker_lib/uaes/resources/) 中的 `SheetModel`、`SectionModel`、`ColumnModel` 表达表、区、字段角色和定位别名。签字、印章、勾选等也可以声明要观察的角色和位置，不把 Word 或 PDF 的文档字段硬塞进表格。资源不存阈值、适用条件或“条款号 → 方法名”。
2. **Fluent API：如何取证。** 复用已有的 [Table → Sheet → Section → Row](src/audit/engine/rule_engine/fluent.py)；非表格原件用[检查工具](src/audit/tools/README.md)做定位和观察。读取链返回原件值和位置。所有可能值都要比对的规则，不用默认取第一个字段的访问方式证明唯一；不要让缺失、冲突和未读变成同一个值。
3. **规则 DSL：什么算满足。** `all_of`、`any_of`、逐项条件以及 `require`、`rule_all` 放在条款入口。比较对象、适用范围、阈值和例外都是条款参数。无需新语法，也不要把整段规则藏进命名包装函数。特殊事实确实需要独有的读取时，只在读取层实现它，不替上层下结论。

例如，在同一条款里先分别观察签字和印章，再组合替代条件：

```python
from audit.tools.compare import all_of, any_of
from audit.tools.rules import require

signed = all_of((supplier_signature, customer_signature))
sealed = any_of((controlled_stamp, contract_seal))
decision = require(
    all_of((signed, sealed)),
    passed="双方签字齐全，且有一种认可的印章。",
    failed="原件证实签字或印章要求未满足。",
    unknown="签字或印章尚未核实。",
)
```

三个值分别表示证实满足、证实不满足、尚不能判定。先证明比较双方的身份和字段角色，再分别组合独立要求。已经配对的名义值确实不同，即使下公差未读到也保留不符合；但身份未能唯一配对时，不可拿任意候选值证明不符合。不要在 `all_of` 前先把含有未知值的判断整体改成未知。

对独立要求分别写条件并用 `rule_all` 聚合，把已证实的缺陷与未核实的事项分开。真实的执行错误也要保留诊断，不能当作原件缺项。条款最后附上原件依据和范围。不能靠空集合、同批另一个不匹配的件号或从另一份文件借来的单位得出通过。

## Audit IR：原件事实与规则之间的公共表示

Audit IR 是普通 Python 中间值，不是新语法、另一套运行器，也不替代现有资源声明、Fluent API 或条款入口。只有需要保留并重用的语义才进入这一层。工具按用途、导入位置和最小用例列在[检查工具](src/audit/tools/README.md)。

| 层 | 输入与输出 | 不做什么 |
|---|---|---|
| 资源 DSL | 标签、字段角色、单位声明适用的区域、可读取的版式 | 不写阈值、合格条件或条款映射 |
| Fluent 取证 | 原件/区域 → 角色绑定的值、值的位置、标签或单位出处、读取覆盖 | 不从另一份文件补本件的值，不把候选当唯一对象 |
| Audit IR | 已定位的事实 → 可比较的标识、量值、规格和覆盖状态；保留原文 | 不知道客户名、条款号、PASS/NG 或报告文案 |
| 规则 DSL | 按条文组合定位、同批关联、比较、量词和例外 → 判定与依据 | 不直接读格式，不让模型决定合格 |
| 结果 | 保留原件定位、结论、未核范围和独立补件义务 | 不为展示重判或抹掉已证实不符合 |

公共层按五组最小操作组织，不为操作造新语法或注册表：

| 操作 | 输入 → 输出 | 不能丢的约束 |
|---|---|---|
| **读** | 原件区域 → 带出处的字段或量值 | 保留原文、位置、适用单位；未读、空白和冲突不同 |
| **绑定** | 字段、候选记录 → 已确认的对象和对应关系 | 不把图号替代件号，不从多值中挑能通过的证据 |
| **核范围** | 原件与读取回执 → 哪些范围已核、哪些未核 | 缺项和默认值都要求相关范围已核；见证可以独立成立 |
| **比** | 已绑定事实 → 一处明确关系 | 共用解析；是否逐分量、比区间或配同一行由条文决定 |
| **组合** | 各项真／假／未知 → 条款结果与依据 | 条文定义量词和例外；独立成立的不符合不被无关的未读抹掉 |

同一套量值能用于 PCE 逐项比名义值和上下偏差，也能用于 MSA 比区间；相同区间不能替代分量一致。CP 的匹配先固定一个特性，同一记录里的竞争规格互相矛盾时不能择优。报告归并是展示层的职责，不在 IR 增加整改指令。

维护门槛：新增版式优先改资源和读取，新增业务条件优先在条款里用普通 Python 组合。新公共操作必须有真实重复语义和调用方；仅转发或换名不算能力。用原件入口测试同值异式、同数字异单位、同区间异分量、未读和证实缺失等成对用例；也要断言实际原件位置和独立补件身份。

## 使用工厂入口的叶子

仍使用 `checker:create_audit` 的理想、蔚来叶子按下面的约定维护。不要新增 UAES 工厂绑定。

| 位置 | 放什么 | 不放什么 |
|---|---|---|
| 叶子 `src/audit/checkers/<公司>/<叶子>/` | `checker.py`、`resources.py` 两份文件 | 条文、判定与读取代码，其他文件 |
| 共享库 `src/audit/checker_lib/<公司>/` | 读取类，以及每条条款的判定方法 | 别的公司的实现 |

一类文件对应一个叶子，叶子编号与预置规则的条目一致（如理想控制计划是 `L08`）。

### checker.py

每个叶子都是下面这 8 行，只改第一行说明里的叶子编号：

```python
"""Example Lxx runs the registered reader implementation for each bound clause."""

from audit.checker_lib.agents import AgentAudit
from resources import RESOURCE


def create_audit(audit_file, rule, group_context=None):
    return AgentAudit(audit_file, rule, group_context, resource=RESOURCE)
```

不在这里继承 `AgentAudit`，不在运行时生成类，也不给读取类挂方法。

### resources.py

只写一个纯数据的 `RESOURCE`：不 import，不写循环、推导式或函数调用。

```python
RESOURCE = {
    "customer": "理想",
    "preset_key": "Lxx",
    "carriers": {".xlsx": "audit.checker_lib.li.example:Example"},
    "methods": {"Lxx:1": "rule_1"},
}
```

- `carriers`：原件后缀 → `audit.checker_lib.<本公司>.<模块>:<类>`，只能指向本公司共享库里的类。
- `methods`：条款编号 → 类上的方法名，每条有程序的条款一项；它就是这个叶子的条款登记。
- 可选 `implementation_rules`：读取类自己有条款编号时用。

### 工厂式共享库

- 每种文件类型一个模块、一个类，直接继承本公司的共享读取类或通用的 `audit.checker_lib.excel_agent.ExcelAgent`。文件类型之间不互相继承，同一类型内也不分层继承。
- 每条条款一个方法，用 `audit.checker_lib.excel_agent.rule` 装饰器声明在类上（`@rule("简述")`）。运行时按 `methods` 里的方法名在类的声明里找；没声明的方法不会被执行。
- 写成普通的模块和类：不用 `type(...)` 现场造类，不用 `globals().update` 注入名字，需要什么就 import 什么。
- 共享库只留已安装叶子正在用的实现。规则换了就在这个类里直接改：被替换的方法连同只测它们的测试一起删除，不留旧版本的类供旧叶子或旧真值使用；旧版本看 Git 历史。
- 模块名、类名、方法名和注释里不写版本号或修订号（`v1`、`R4`、`Revision4`、`_r4` 之类）。名字说的是文件类型和它检查什么，不是它属于哪一版。
- 几个文件类型共用的代码放进本公司目录下的一个模块，不在每个模块里各抄一份。别的模块需要的名字直接 import，不经由“模块对象.名字”或类属性转手读取。
- 判「通过」之前，每做一次真正的比较就调用一次 `ctx.record_execution()`（规则上下文记下证据单元格、完成一段扫描或一次检索时会自动计数，只在 Python 里比较的要自己登记）。线上审核会把零核对的「通过」改判为技术错误（`agent.mapping.unproven_pass`）。

## 候选与转正

- 候选叶子放在 `assets/<客户>/rulebook/<版本>/candidates/m<修订>/<公司>/<叶子>/`，和对应正式叶子同形（UAES 只有 `checker.py`，工厂式另有 `resources.py`），条文同样取规则主线。用 `corpus_contracts.candidate_run` 试跑，见 [检查程序试跑与参考](../../docs/rules.md#检查程序试跑与参考)。
- 工厂式候选的判定代码写进共享库时放在单独的模块里，不改正式叶子正在用的类和方法；候选的 `resources.py` 指向它。
- 转正：把验证过的候选替换进对应客户正式目录；工厂式候选实现并回正式模块并删除临时入口。仓库变更不是上线回执，部署以[仓库标准和读回](../../docs/rules.md#部署标准)为准。

## 测试

- 叶子的结构和条款登记由 `packages/audit/tests/test_predefined_checker_directory.py` 检查。改完叶子或条文先跑 `uv run --no-sync python -m scripts.compile_preset_rules`（改条文后重编，CI 用 `--check`），再跑它。
- 判定方法用真实样本测，测试放在 `tests/corpus/contracts/tests/`。样本试跑（`corpus_contracts.uaes_samples.run_batch`、`candidate_run`）按线上规则出结论，零核对的「通过」同样显示为技术错误。叶子要用 `audit.standard_suites._load_leaf` 读出，再交给 `agent.execution.audit_runtime.run_audit`（或 `_load_program`）按产品路径执行。不要按文件路径用 `importlib` 加载模块，仓库约定测试会拒绝。
- 只跑受影响的测试。

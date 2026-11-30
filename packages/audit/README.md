# audit：检查程序怎么写

新增、修改或转正一个客户的检查程序时按本页做。条款写法、试跑、切换审核的流程见 [docs/rules.md](../../docs/rules.md) 第 7、8 步；哪些文件受保护见仓库根目录 [AGENTS.md](../../AGENTS.md)。

## 检查程序的验收目标

新增、修改或转正检查程序时，按以下目标验收。适用于所有客户和文件类型，不改变条款原意。

- **换原件、换版式仍能检查。** 用原件内容识别文档类型、表格和字段，不依赖样本文件名、固定位置或某一份模板。任何未读完的范围都不能当成已经核对。
- **按字段含义取值，按条款比较。** 从条款要求的文件和字段读取事实；跨文件的值只用于条款明确要求的比对，不替原件补值。只做条款允许的归一化；需要换算时，单位须有原件依据。角色不明、值冲突或单位不明时，不选一个能通过的值。
- **每个结论都能回到原件核对。** 程序按条款判定，模型只负责读取。证据说明来自哪份文件、哪一页或哪张表的哪一处，以及实际读到了什么。读不到不等于原件缺失；各结论的含义见根目录 [AGENTS.md](../../AGENTS.md)「术语」。原件已证实的独立不符合，不因其他证据不足而抹掉。

验收至少用不同的原件或版式验证受影响的能力。涉及识别时，要从识别入口验证，不能预先指定类型。参考判定只用于事后比较差异，不作为运行输入；不能为提高样本一致率加入例外。

读取时，先用原生结构和明确、可解释的业务知识；只有这些不足以核实条款所需事实时，才用模型补读。只发送必要的原文，重复内容去重，按文件和条款合批，不逐行调用。新增模型读取要有不随明细行数增长的调用上限；后一步确实依赖前一步发现时，才拆成有上限的多步。超出读取范围要说明尚未核实，不得用模型猜测原件缺项或改写已核实的事实。

## UAES：资源声明、Fluent 取证、规则组合

在 `checkers/uaes/<叶子>/checker.py` 按条款号找 `@clause`。这一层用普通 Python 表达条文：从哪个范围取哪个字段、比较什么、什么条件适用、读不到时怎么处理。用 `ok`、`ng`、`unable` 或 `na` 返回判定、理由和原件依据。叶子只保留 `checker.py` 和 `rules.json`；编号只在 `@clause` 登记，条文仍在 `rules.json`，不另做方法映射。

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

**标识先于比对。** 匹配以条款要求的文件、零件、字段与特性为准。件号、图号、显示名称是不同角色。相似名称和邻近位置只能帮助定位，不能替代同一性。没有唯一证据时，不从候选中挑一个能通过的值。

**单位属于量值，不属于一次审核。** 名义值、上偏差、下偏差分别保留可适用的原件单位和出处；同一量值上的冲突不能悄悄消解，不同量值各用明确单位不是冲突。物理比较先判断量纲，再用精确数值换算；没有单位出处、单位冲突或暂不支持的量纲都不能证明等价。条款如果比较的是原件写法而非有单位的物理量，必须选择对应的操作，不能偷偷套用默认单位。

例如，同一个规格可供三种方式使用：

- **逐分量比较**：名义值、上偏差和下偏差分别比较，区间端点相同不代替三项相等。
- **区间比较**：当条文只比较范围时，才从已知规格计算端点。
- **同记录配对**：特性名和完整规格必须来自同一记录；不能用字符串子串命中另一个规格。

**覆盖是事实，不是读到了几条。** 按原件和范围记录已读与未读。找不到只表示这次读取没得到证据；只有覆盖了条款要求的范围，才可能证明缺失。存在性有独立成立的见证可以满足；全称要求还需要完整范围。其它独立条件未读不抹掉已证实的不符合，但对象本身身份未定时，不能把候选的值当作其不符合证据。

验收用成对的原件场景：同一事实换版式、明确跨单位等价、同数字异单位、端点相同但分量不同、部分页面未读及另一个强证据已证实不符合。用实际条款入口同时断言判定、依据（含单位出处）和拟补文件。不为复现用件号、文件名或固定行号编码例外。

## 使用工厂入口的叶子

仍使用 `checker:create_audit` 的理想、蔚来叶子按下面的约定维护。不要新增 UAES 工厂绑定。

| 位置 | 放什么 | 不放什么 |
|---|---|---|
| 叶子 `src/audit/checkers/<公司>/<叶子>/` | `rules.json`、`checker.py`、`resources.py` 三份文件 | 判定、读取代码，其他文件 |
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
- `methods`：条款编号 → 类上的方法名，每条条款一项。
- 可选 `implementation_rules`：读取类自己有条款编号时用。

### rules.json

- `rules[]` 的 `id`、`rule_to_check` 与预置规则逐字一致；`checker_binding` 每条都是 `"checker:create_audit"`。
- `type`、`preset_key`、`customers`、`related_suite_keys`、`directory_coverage` 等照已有叶子填。

### 工厂式共享库

- 每种文件类型一个模块、一个类，直接继承本公司的共享读取类或通用的 `audit.checker_lib.excel_agent.ExcelAgent`。文件类型之间不互相继承，同一类型内也不分层继承。
- 每条条款一个方法，用 `audit.checker_lib.excel_agent.rule` 装饰器声明在类上（`@rule("简述")`）。运行时按 `methods` 里的方法名在类的声明里找；没声明的方法不会被执行。
- 写成普通的模块和类：不用 `type(...)` 现场造类，不用 `globals().update` 注入名字，需要什么就 import 什么。
- 共享库只留已安装叶子正在用的实现。规则换了就在这个类里直接改：被替换的方法连同只测它们的测试一起删除，不留旧版本的类供旧叶子或旧真值使用；旧版本看 Git 历史。
- 模块名、类名、方法名和注释里不写版本号或修订号（`v1`、`R4`、`Revision4`、`_r4` 之类）。名字说的是文件类型和它检查什么，不是它属于哪一版。
- 几个文件类型共用的代码放进本公司目录下的一个模块，不在每个模块里各抄一份。别的模块需要的名字直接 import，不经由“模块对象.名字”或类属性转手读取。
- 判「通过」之前，每做一次真正的比较就调用一次 `ctx.record_execution()`（规则上下文记下证据单元格、完成一段扫描或一次检索时会自动计数，只在 Python 里比较的要自己登记）。线上审核会把零核对的「通过」改判为技术错误（`agent.mapping.unproven_pass`）。
- 读图、转写等模型请求一个一个发，不用线程池并发。线上执行环境的模型网关一次只处理一个请求，排队时间也算进单个请求的时限，并发发出的请求会在队尾超时。

## 候选与转正

- 候选叶子放在 `assets/<客户>/rulebook/<版本>/candidates/m<修订>/<公司>/<叶子>/`，和对应正式叶子同形：UAES 用两份文件和直接条款登记，仍使用工厂的客户用三份文件。
- 工厂式候选的判定代码写进共享库时放在单独的模块里，不改正式叶子正在用的类和方法；候选的 `resources.py` 指向它。转正时把它并回该文件类型唯一的模块和类，候选模块随之删除。
- 转正（切换审核）按 [docs/rules.md](../../docs/rules.md) 第 8 步。

## 测试

- 叶子的结构由 `packages/audit/tests/test_predefined_checker_directory.py` 检查。改完叶子先跑它，再跑 `python scripts/compile_v4_presets.py --check`。
- 判定方法用真实样本测，测试放在 `tests/corpus/contracts/tests/`。样本试跑（`corpus_contracts.uaes_samples.run_batch`、`candidate_run`）按线上规则出结论，零核对的「通过」同样显示为技术错误。叶子要用 `audit.standard_suites._load_leaf` 读出，再交给 `agent.execution.audit_runtime.run_audit`（或 `_load_program`）按产品路径执行。不要按文件路径用 `importlib` 加载模块，仓库约定测试会拒绝。
- 只跑受影响的测试。

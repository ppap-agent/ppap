# audit：检查程序怎么写

新增、修改或转正一个客户的检查程序时按本页做。条款写法、试跑、切换审核的流程见 [docs/rules.md](../../docs/rules.md) 第 7、8 步；哪些文件受保护见仓库根目录 [AGENTS.md](../../AGENTS.md)。

## 检查程序的验收目标

新增、修改或转正检查程序时，按以下目标验收。适用于所有客户和文件类型，不改变条款原意。

- **换原件、换版式仍能检查。** 用原件内容识别文档类型、表格和字段，不依赖样本文件名、固定位置或某一份模板。任何未读完的范围都不能当成已经核对。
- **按字段含义取值，按条款比较。** 从条款要求的文件和字段读取事实；跨文件的值只用于条款明确要求的比对，不替原件补值。只做条款允许的归一化；需要换算时，单位须有原件依据。角色不明、值冲突或单位不明时，不选一个能通过的值。
- **每个结论都能回到原件核对。** 程序按条款判定，模型只负责读取。证据说明来自哪份文件、哪一页或哪张表的哪一处，以及实际读到了什么。读不到不等于原件缺失；各结论的含义见根目录 [AGENTS.md](../../AGENTS.md)「术语」。原件已证实的独立不符合，不因其他证据不足而抹掉。

验收至少用不同的原件或版式验证受影响的能力。涉及识别时，要从识别入口验证，不能预先指定类型。参考判定只用于事后比较差异，不作为运行输入；不能为提高样本一致率加入例外。

读取时，先用原生结构和明确、可解释的业务知识；只有这些不足以核实条款所需事实时，才用模型补读。只发送必要的原文，重复内容去重，按文件和条款合批，不逐行调用。新增模型读取要有不随明细行数增长的调用上限；后一步确实依赖前一步发现时，才拆成有上限的多步。超出读取范围要说明尚未核实，不得用模型猜测原件缺项或改写已核实的事实。

## UAES：用通用操作组合条款

在 `checkers/uaes/<叶子>/checker.py` 按条款号找 `@clause`。这一层用普通 Python 表达条文：从哪个范围取哪个字段、比较什么、什么条件适用、读不到时怎么处理。用 `ok`、`ng`、`unable` 或 `na` 返回判定、理由和原件依据。叶子只保留 `checker.py` 和 `rules.json`；编号只在 `@clause` 登记，条文仍在 `rules.json`，不另做方法映射。

维护单条规则时，可以直接传入本地原件，不用构建审核任务：

```python
from pathlib import Path
from audit.checkers.uaes.U13.checker import clause_1

result = clause_1(Path("样品照片.jpg"))
print(result.status, result.suggestions, result.evidence)
```

复用的是**操作**，不是某条规则。定位、读取、目视、同批、比对的公共函数见[检查工具索引](src/audit/tools/README.md)。例如，从文件类型登记表取得控制计划标题，再把标题作为参数交给 `source_title_location`，不为某一条款另写标题匹配器。字段别名、允许值、阈值、所需签署角色等可以因客户或条款而异，由调用方明确传入；共享操作不按客户名、文件类型或条款号选择业务结论。

- 先找现有的定位、读取、比较和集合操作。规则专用的整段判定留在条款里，不包装成一个按业务事项命名的库函数。不要为了复用引入执行语言、平行注册表或只负责转发的层。
- 文档各载体可以有各自的读取方式；找到事实之后，用同一段条款条件判定。读取器交回事实、原件位置和未读范围，不决定这些事实是否符合条文。
- 同一条款有独立要求时，分别取证，保留每项已证实的不符合。证据不足与明确缺失不能混用。一次审核可以复用同一原件的读取结果，不共享另一条款的结论或依据计数。

例如，「一组签字都存在，且至少有一种认可标识可见」可以用同一组操作描述，不必造一个专用函数：

```python
from audit.tools.compare import all_of, any_of
from audit.tools.visual import is_present

signed = all_of(is_present(state, unreadable=None) for state in signature_states)
recognized = any_of(is_present(state, unreadable=False) for state in accepted_mark_states)
condition = all_of((signed, recognized))
```

上面只组合观察值，最终还要在条款里给出依据和理由。`unreadable=None` 与 `unreadable=False` 是两种明确写出的条文口径；尚未读取一律是未知。空输入不证明满足。不要把未知用 Python 的 `bool()` 变成不符合，也不要用 `any_of` 替代本应逐项核实的要求。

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
- 几个文件类型共用的代码放进本公司目录下的一个模块（如 `uaes/reader.py`、`uaes/records.py`），不在每个模块里各抄一份。别的模块需要的名字直接 import，不经由“模块对象.名字”或类属性转手读取。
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

# UAES 审核规则

## 当前规则与程序

- 查要求时直接读[联电规则 HEAD](rulebook/HEAD/条文/)，例如 [CP.json](rulebook/HEAD/条文/CP.json) 中的 `CP:5`。修改时按[规则 SOP](../../docs/rules.md#规则主线)记录依据并重新编译。
- 查实现时从[客户类型范围](../../packages/product/src/product/customers.py)和[条款登记](../../packages/audit/src/audit/customer_leaves.py)定位[正式检查程序](../../packages/audit/src/audit/checkers/uaes/)，按条款号查 `@clause`。快速预检与正式审核共用条文和检查程序。实现及验证见[检查程序规范](../../packages/audit/README.md)。
- 查某轮结论时读该轮受理快照。查线上新任务时按[部署标准](../../docs/rules.md#部署标准)核对实际发布的条文、程序和绑定。

## 处理联电反馈

先核对联电人员的原始反馈、适用的客户与文件类型、同版原件和具体位置。保留出处，区分客户明确要求、试用时观察到的现象和平台裁定。

- 条文已明确时，检查读取、判定和报告，用原件及反例验证修复。
- 反馈指出要求遗漏或冲突时，核对适用模板、填写说明、原始答复和已批准裁定。依据充分时按规则 SOP 同步规则 HEAD 和检查程序。仍有会改变结论的歧义时，仅澄清未定部分。
- 反馈和独立模型参考用于定位差异。按[试跑与参考](../../docs/rules.md#检查程序试跑与参考)从原件独立核验，不把反馈或模型结论当作标准答案。

## 证据与追溯

用 [templates](templates/) 核对适用版本的填写说明，用 [samples](samples/) 复查原件。按[候选程序说明](写检查程序.md)试跑或按[参考判定说明](benchmarks/参考判定.md)独立核对。评测统一使用[联电基准 HEAD](benchmarks/HEAD/)。

在 Git 中查旧版文件。问卷和已冻结的修订按客户、版本和修订号在规则页追溯。保留已登记的修订身份、条款编号和答复依据。

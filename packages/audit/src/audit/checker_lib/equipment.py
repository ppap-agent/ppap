"""Equipment development fields and the conditional duty to remedy a failed acceptance."""

from audit.proofs import EachRow, InSetExpect, NonEmptyExpect, RowCondition

EQUIPMENT_PROCESS = "产线/工序"
EQUIPMENT_DEVELOPMENT = ("设备", "供应商", "设备型号", "利旧设备数量", "新采购设备数量", "设备通用情况", "计划到位时间")
EQUIPMENT_ACCEPTANCE = ("验收结果", "整改措施", "整改计划")
EQUIPMENT_VALUE = NonEmptyExpect(blank_tokens=("none", "nan", "na"))
EQUIPMENT_HEADERS = (EQUIPMENT_PROCESS, "设备开发", "设备验收", *EQUIPMENT_DEVELOPMENT, *EQUIPMENT_ACCEPTANCE)


EQUIPMENT_ALIASES = {name: (name,) for name in EQUIPMENT_HEADERS}
EQUIPMENT_SHEETS = ("验收清单", "开发计划")
EQUIPMENT_EXCLUDE = ("变更", "更新", "指南")


def development(customer: str) -> EachRow:
    return EachRow(customer, EQUIPMENT_PROCESS, EQUIPMENT_DEVELOPMENT, EQUIPMENT_VALUE)


def acceptance(customer: str) -> EachRow:
    result, *actions = EQUIPMENT_ACCEPTANCE
    condition = RowCondition((result,), InSetExpect(allowed=("不通过", "条件通过")), required=EQUIPMENT_VALUE)
    return EachRow(customer, EQUIPMENT_PROCESS, tuple(actions), EQUIPMENT_VALUE, when=condition)

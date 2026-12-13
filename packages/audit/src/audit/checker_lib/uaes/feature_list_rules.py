"""Static roles and criteria for feature list."""

from audit.checker_lib.uaes.special_characteristics import (
    NAMES,
)

SIGNATURES = {
    "prepared": "供应商编制栏有手写签字（或电子手写签名图层），不是打印体姓名",
    "checked": "供应商审核栏有手写签字（或电子手写签名图层），不是打印体姓名",
    "approved": "供应商批准栏有手写签字（或电子手写签名图层），不是打印体姓名",
    "stamp": "签署区至少有一处印章（受控章或公章，含电子签章图层）",
}

ROW_FIELDS = (("编号", ("特性编号",)), ("特性名称", NAMES), ("特性及公差", ("特性值",)), ("特性类型", ("特性类别",)))

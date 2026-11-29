"""Original labels and visual questions for the UAES F-PU-166 form."""

TITLE = "测量比较报告"
SIGNERS = ("供应商", "UAES技术中心", "UAES测量部门", "UAES供应商质量开发工程师")
FORMATS = frozenset({".xlsx", ".xlsm", ".xls", ".pdf", ".docx"})
FIELDS = {
    **{f"sign_{index}": f"测量比较报告底部“{name}”字段对应区域有真实签字；预印姓名、其他位置的签字或空白为false。" for index, name in enumerate(SIGNERS)},
    "supplier_seal": "测量比较报告底部“供应商”签署区盖有供应商的有效印章；只有“盖章”文字或空白为false。",
}

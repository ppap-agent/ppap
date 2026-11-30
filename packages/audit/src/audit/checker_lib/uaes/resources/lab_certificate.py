"""Certificate identity, expiry and accreditation, and the issuing roles of same-batch reports."""

from audit.checker_lib.uaes.resources import PER_PAGE, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS

LAB_DEADLINE = ("截止日期", "有效期至", "有效期截止日期", "证书有效期至")
LAB_REPORT_NAMES = ("试验报告", "验证报告", "DVR", "DV报告", "PV报告")

HOLDER = ("实验室名称", "被认可机构名称", "被认可机构", "Name of laboratory", "Laboratory Name", "Name of conformity assessment body")
ISSUER = ("出具实验室", "出具实验室名称", "检测实验室名称", "检测机构", "报告签发机构", "Issuing Laboratory", "Testing Laboratory", "实验室名称", "Laboratory Name")
ISSUE_DATE = ("签发日期", "报告日期", "发布日期", "批准日期", "Date of issue", "Issue date", "Report date")


MARKS = {
    "cnas": "CNAS（含中国合格评定国家认可委员会全称）",
    "dakks": "DAkkS（含 Deutsche Akkreditierungsstelle）",
    "a2la": "A2LA",
    "ukas": "UKAS",
    "ilac_mra": "ILAC-MRA互认标志（不是单独的ILAC字样）",
    "other": "其他机构的认可标识，原件同时明确说明该签发机构是ILAC互认成员；成员资格无法从证书确认时返回未知，不靠常识猜",
}


FIELDS = {
    "issuer_seal": "证书上盖有发证机关（认可机构）的印章；只有文字“印章/盖章”或空白不算。",
    "iso17025": "原件明确以ISO/IEC 17025认可本证书所列实验室，而非引用试验方法、其他机构资质、未取得或待申请的认可。",
    "lab_name": "原件写明本证书实际认可的实验室名称且可读。空栏、占位词、客户名称或发证机关名称不能代替。",
    **{key: f"原件上是本证书为所列实验室实际签发的认可标识或等效签发字样：{label}。否定、示例、申请、无关机构的标识均不算。" for key, label in MARKS.items()},
}


FORMATS = frozenset({".xlsx", ".xlsm", ".xls", ".pdf", ".docx"})
PDF_LAYOUT = PER_PAGE
LABEL_BOUNDS = (WHOLE_SHEET_ROWS, WHOLE_SHEET_COLS)

# Explicitly identified entities on the certificate or its appendix, never inferred from a similar name.
COVERAGE_INCLUDED = ("认可分支机构", "获认可的子公司", "覆盖实验室", "认可范围内的实验室")
COVERAGE_EXCLUDED = ("不覆盖实验室", "不予认可的实验室", "不在认可范围的实验室")
COVERAGE_SCOPE = ("认可范围", "认可范围说明", "适用范围", "说明")
COVERAGE_NEGATIVE = ("不在认可范围", "不在认可范围内", "不属于本证书认可范围", "不在本证书认可范围内")

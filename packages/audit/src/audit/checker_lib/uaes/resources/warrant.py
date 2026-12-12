"""Read-only roles, layout aliases and transcription contracts for a UAES warrant."""

from __future__ import annotations

from typing import Any

from audit.checker_lib.uaes.resources import control_plan
from audit.models import ModelObservation

OTHER = ("other", "其它", "其他")


_TEXT = {"type": ["string", "null"]}


_MARK = {"type": ["boolean", "null"]}


# Coordinates in the image supplied to this one request, not the PDF or an earlier view.
_BOX = {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 1000}, "minItems": 4, "maxItems": 4}


def _object(**properties: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(properties), "properties": properties}


_FIELD = _object(present=_MARK, value=_TEXT)


_CHOICE = _object(present=_MARK, options={"type": "array", "items": _object(label=_TEXT, checked=_MARK)})


IDENTITY = {
    "part_name": "零件名称（Part Name）",
    "customer_part_number": "客户零件号（Cust. Part Number）",
    "drawing_number": "图纸号（Shown on Drawing No.）",
    "organization_part_number": "供应商零件号（Org. Part Number）",
    "engineering_change_level": "工程更改级别（Engineering Change Level）",
    "engineering_change_level_date": "日期（编制，工程更改级别的日期 Dated）",
    "additional_engineering_changes": "其他工程更改（Additional Engineering Changes）",
    "additional_engineering_changes_date": "日期（修订，其他工程更改的日期 Dated）",
}


SAFETY = ("safety_government_regulation", "安全及政府条例（Safety and/or Government Regulation）")


WEIGHT = ("weight", "零件净重（Weight kg）")


ORDER = ("purchase_order", "采购订单号（Purchase Order No.）")


TOOLING = ("tooling_number", "模具/工装编号（Tool / Tooling No.）")


EXPLANATION = ("explanation", "说明/解释/备注（Explanation/Comments）")


SUPPLIER_AREA = ("organization_area", "供方制造厂资料（Organization Manufacturing Information）")


SUPPLIER_NAME = ("supplier_name", "公司名称（Supplier Name）")


CUSTOMER_AREA = ("customer_area", "买方资料（Customer Submittal Information）")


CUSTOMER = {
    "customer_name_division": "采购方及部门（Customer Name/Division）",
    "buyer_code": "采购方代码（Buyer/Buyer Code）",
    "application": "应用（Application）",
}


SUBSTANCES = ("substances_of_concern_reported", "是否报告了受客户关注的材料信息（Substances of Concern）")


IMDS = ("imds_submission", "以IMDS或者其它客户格式递交（Submitted by IMDS or other customer format）")


SIGNATURE = ("supplier_authorized_signature", "供方代表签字（Supplier Authorized Signature）")


CONTACT = {
    "print_name": "打印姓名（Print Name）",
    "title": "职务（Title）",
    "phone": "电话号码（Phone No.）",
    "email": "电子邮箱（E-mail）",
    "signed_date": "签署日期（签字栏旁的 Date）",
}


REASON = ("reason_for_submission", "提交原因（Reason for Submission）")


REASON_OTHER = ("reason_other_text", "“其它----请说明（Other - please specify）”旁边的说明")


LEVEL = ("requested_submission_level", "要求提交的等级（Requested Submission Level）")


RESULTS_AREA = ("results_area", "提交结果（Submission Results / Results）")


RESULTS = {
    "dimensional": "尺寸结果（Dimensional）",
    "material": "材料／性能结果（Material / Functional）",
    "appearance": "外观结果（Appearance）",
    "statistical": "统计过程数据（Statistical Process Package）",
}


MEETS = ("meets_requirements", "这些结果满足所有图样和规范要求（These results meet all drawing and specification requirements）")


SEAL = ("ink_seal", "页面上用印泥盖的实际印章")


# A result: whether it is printed, whether its box is checked, and any value written for it (OK/NG, 合格 …).
_RESULT = _object(present=_MARK, checked=_MARK, value=_TEXT)


SCHEMA = _object(
    **{name: _FIELD for name in IDENTITY},
    **{SAFETY[0]: _CHOICE, WEIGHT[0]: _object(present=_MARK, value=_TEXT, precision_as_written=_TEXT), ORDER[0]: _FIELD, TOOLING[0]: _FIELD, EXPLANATION[0]: _FIELD},
    **{SUPPLIER_AREA[0]: _object(present=_MARK), SUPPLIER_NAME[0]: _FIELD, CUSTOMER_AREA[0]: _object(present=_MARK)},
    **{name: _FIELD for name in CUSTOMER},
    **{SUBSTANCES[0]: _CHOICE, IMDS[0]: _FIELD},
    **{SIGNATURE[0]: _object(present=_MARK, field_box={"anyOf": [_BOX, {"type": "null"}]})},
    **{name: _object(present=_MARK, value=_TEXT, role_as_written=_TEXT) if name == "title" else _FIELD for name in CONTACT},
    **{REASON[0]: _CHOICE, REASON_OTHER[0]: _FIELD, LEVEL[0]: _CHOICE},
    **{RESULTS_AREA[0]: _object(present=_MARK)},
    **{name: _RESULT for name in RESULTS},
    **{MEETS[0]: _CHOICE},
)


_LABELS = (
    *IDENTITY.items(),
    SAFETY,
    WEIGHT,
    ORDER,
    TOOLING,
    EXPLANATION,
    SUPPLIER_AREA,
    SUPPLIER_NAME,
    CUSTOMER_AREA,
    *CUSTOMER.items(),
    SUBSTANCES,
    IMDS,
    SIGNATURE,
    *CONTACT.items(),
    REASON,
    REASON_OTHER,
    LEVEL,
    RESULTS_AREA,
    *RESULTS.items(),
    MEETS,
)


PROMPT = (
    "这是一页零件提交保证书（PSW）的原件图像。请把图中可见内容按 JSON Schema 转写，只转写，不判断是否合格。\n"
    "present：表单上印有该栏位、区域或选项组的标签为 true，没有为 false，看不清为 null。\n"
    "value：照原样转写栏中填写的内容（打印或手写均可），栏位空白写空字符串，看不清写 null。\n"
    "options：按表单顺序列出该组的每一个选项；实际被勾选（√、×、涂黑等）为 true，明确未勾选为 false，看不清为 null。\n"
    "提交结果的四项（尺寸、材料/性能、外观、统计）：checked 为该项勾选框是否被勾选；value 转写该项旁写出的结论或数值，没有写空字符串。\n"
    "供方代表签字：field_box 只圈出包含供方签字标签及整条填写线的局部区域，不取顾客签字栏。按整张图左、上、右、下各 0–1000 标坐标；无法定位写 null。\n"
    "Title 的 value 照抄；role_as_written 只抄实际表示该人职务的原文字段内容，不从公司名、部门或邮箱推定职务；没有可辨识的职务写 null。\n"
    "字段与表单标签的对应：\n" + "\n".join(f"{name}: {label}" for name, label in _LABELS)
)


# A scanned warrant is transcribed in three requests over the same page image, one per region of the form. The whole
# schema in one request ran the image model past its fixed output limit (4096 tokens) before it answered.
PARTS = (
    (*IDENTITY, SAFETY[0], WEIGHT[0], ORDER[0], TOOLING[0], EXPLANATION[0]),
    (SUPPLIER_AREA[0], SUPPLIER_NAME[0], CUSTOMER_AREA[0], *CUSTOMER, SUBSTANCES[0], IMDS[0], SIGNATURE[0], *CONTACT),
    (REASON[0], REASON_OTHER[0], LEVEL[0], RESULTS_AREA[0], *RESULTS, MEETS[0]),
)


assert sorted(name for part in PARTS for name in part) == sorted(SCHEMA["properties"])


def part_request(names: tuple[str, ...]) -> tuple[str, dict[str, Any]]:
    """The prompt and schema for one region of the form: the shared instructions, only this region's labels."""
    head = PROMPT[: PROMPT.index("字段与表单标签的对应：")]
    labels = "\n".join(f"{name}: {label}" for name, label in _LABELS if name in names)
    return head + "本次只转写下列字段，字段与表单标签的对应：\n" + labels, _object(**{name: SCHEMA["properties"][name] for name in names})


# The locator proposes regions, not positive/negative business facts. The crop reader gets only actual local pixels.
_STAMP_SEARCH = _object(fully_examined=_MARK, candidates={"type": "array", "items": _BOX})


_STAMP_FIND = (
    "逐处查看本图，圈出每个可能的独立盖章印迹，不限颜色、形状、文字或盖章位置。"
    "无法区分是印迹、印刷标志、手写还是数字签名的也圈出待核。返回各图形本身的紧框 [左,上,右,下]，本图横纵轴各为0至1000。"
    "整片边缘均清楚且已完整检查、没有遗漏疑似印迹才填 fully_examined=true；未能检查全部填null。清楚且没有疑似印迹才返回空列表。不要作审核判断。"
)


_STAMP_LOCAL = _object(kind={"type": "string", "enum": ["imprint", "printed_logo", "handwriting", "digital_signature", "printed_text", "checkbox", "uncertain"]}, detail=_TEXT)


_STAMP_READ = (
    "只描述此局部图像本身。若能直接看见实际盖章印迹，kind=imprint，detail照录印文或描述具体可见的盖印痕迹。"
    "印刷商标、手写签字、数字签字框、打印文字和勾框分别归类，不是盖印。若图形不完整、图文关系不清、不能区别印章与标志，填 uncertain。"
    "不得根据文件类别或上下文推测，不作审核判断。"
)


_SIGN_LOCAL = _object(label=_TEXT, entire_field=_MARK, mark={"type": "string", "enum": ["handwriting", "digital_signature", "printed_text", "blank", "uncertain"]}, detail=_TEXT)


_SIGN_READ = (
    "只读本局部。label 照抄与笔迹或空白直接相连的签字栏标签；entire_field 是这条签字栏从标签到填写线终点是否在图内。"
    "mark 只描述该栏的填写内容：手写笔迹、数字签署、印刷体、空白或不确定，detail 写明看见的笔迹/字样或实际空白线。"
    "不得把邻栏、打印姓名或公司标志算到该栏。"
)

# The F-PU-206 Excel warrant: each field is found by the words of its printed label (all of them, in one cell).
# "right": the value is written right of the label on its row, up to the next label; "above": in the cell above.
XLS_FIELDS = {
    "part_name": (("零件名称",), "right"),
    "customer_part_number": (("客户零件号",), "right"),
    "drawing_number": (("图纸号",), "right"),
    "organization_part_number": (("供应商零件号",), "right"),
    "engineering_change_level": (("工程更改级别",), "right"),
    "additional_engineering_changes": (("其他工程更改",), "right"),
    "weight": (("重量",), "right"),
    "purchase_order": (("采购单号",), "right"),
    "explanation": (("解释/说明",), "right"),
    "supplier_name": (("公司名称",), "above"),
    "customer_name_division": (("采购方及部门",), "above"),
    "buyer_code": (("采购方代码",), "above"),
    "application": (("Application", "应用"), "above"),
    "imds_submission": (("以IMDS",), "right"),
    "print_name": (("打印体姓名",), "right"),
    "title": (("职务",), "right"),
    "phone": (("电话",), "right"),
    "email": (("电子邮件",), "right"),
}


XLS_TOOLING = (("模具编号",), ("工装编号",), ("模具号",))


XLS_DATES = {"engineering_change_level_date": "engineering_change_level", "additional_engineering_changes_date": "additional_engineering_changes"}


XLS_DATE = ("日期",)


XLS_AREAS = {SUPPLIER_AREA[0]: ("供方制造厂资料",), CUSTOMER_AREA[0]: ("买方资料",)}


XLS_CHOICES = {
    SAFETY[0]: (("安全及政府条例",), None),
    SUBSTANCES[0]: (("受客户关注的材料",), None),
    REASON[0]: (("提交原因",), ("要求提交的等级",)),
    LEVEL[0]: (("要求提交的等级",), ("提交结果",)),
}


XLS_SIGNATURE = ("供方代表签字",)


# PSW:6 names the results area with these spellings; the declaration closes it.
RESULT_AREA_NAMES = ("提交结果", "results", "提交检查结果", "提交结果说明")


RESULT_END = ("声明", "declaration")


RESULT_WORDS = {
    "dimensional": ("尺寸", "dimension"),
    "material": ("材料", "性能", "material", "function"),
    "appearance": ("外观", "appearance"),
    "statistical": ("统计", "statistical"),
}

CP_PART_NUMBER = control_plan.HEADER_PART_NUMBER


CP_PART_NAME = control_plan.HEADER_PART_NAME


CP_NOT_PART = ("客户", "供应商", "customer", "supplier", "控制计划编号", "controlplannumber")


CP_HEADING = ("工序名称", "产品特性", "过程特性", "processname", "characteristics")


CP_LABEL_WORDS = ("更改等级", "联系人", "电话", "小组", "批准", "日期", "编号", "名称", "零件号", "版本", "编制", "date", "number", "name")


class EmbeddedMarks(ModelObservation):
    seal: bool | None
    seal_text: str | None
    handwriting: bool | None
    detail: str | None

    @property
    def seal_present(self) -> bool | None:
        # A seal face needs its own legible inscription.
        if self.seal != bool((self.seal_text or "").strip()):
            return None
        return self.seal


EMBEDDED_READ = (
    "这是零件提交保证书工作表中嵌入的一张图片。只描述图片本身，不判断是否合格，不推断是谁签字盖章、是否在本文件上亲笔签署或当场盖章。\n"
    "seal：图中有单位印章的印面图形为 true，即公章、合同章、专用章、受控章等：有圆形、椭圆或方形边框，沿框或框内排着单位名称、章名等文字印文；"
    "不论它是盖出的印迹、扫描图还是电子章图形。商标或表头标志、打印文字或表格、二维码、没有文字印文的几何符号或图标、手写、勾选框、空白为 false。"
    "图形残缺或模糊到不能确定为 null。\n"
    "seal_text：照录印章上的文字印文；读不出或不是印章写 null。\n"
    "handwriting：图中有手写笔迹（签名或手写字）为 true，没有为 false，看不清为 null。\n"
    "detail：写出图中具体可见的内容。"
)


_EMBEDDED_CORRECTION = "仅输出 JSON 对象，包含 seal、seal_text、handwriting、detail 四个字段；seal 和 handwriting 只能是 true、false 或 null。不加解释或代码块。"

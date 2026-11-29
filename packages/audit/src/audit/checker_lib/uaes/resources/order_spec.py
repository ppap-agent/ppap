"""Read-only role labels and field requests for order specification originals."""

# Facts, not a verdict: per-page coverage and located objects. A revision table has different signers.
SIGNER_LABELS = {"supplier_slot": ("供方", "供应商", "supplier"), "customer_slot": ("需方", "采购方", "顾客", "客户", "customer", "purchaser", "uaes", "联合汽车电子")}


OBJECT_KINDS = [*SIGNER_LABELS, "controlled_stamp", "contract_seal", "unreadable_stamp"]


_BOX = {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}


_OBJECT = {
    "type": "object",
    "properties": {"kind": {"type": "string", "enum": OBJECT_KINDS}, "label": {"type": "string"}, "state": {"type": "string", "enum": ["signed", "blank", "visible", "unknown"]}, "bbox": _BOX},
    "required": ["kind", "label", "state", "bbox"],
    "additionalProperties": False,
}


_PAGE = {
    "type": "object",
    "properties": {"page": {"type": "integer"}, "slots_complete": {"type": "boolean"}, "seals_complete": {"type": "boolean"}, "objects": {"type": "array", "items": _OBJECT}},
    "required": ["page", "slots_complete", "seals_complete", "objects"],
    "additionalProperties": False,
}


PAGE_INVENTORY_SCHEMA = {"type": "object", "properties": {"pages": {"type": "array", "items": _PAGE}}, "required": ["pages"], "additionalProperties": False}


PAGE_INVENTORY_PROMPT = (
    "逐张观察这些订货规范原页，转写原页已有的签署栏与印迹，不判定合规。图像顺序对应原页号：{pages}。分别汇报每页是否已看清所有责任签署栏和印迹。"
    "签署栏只列有明确供方或需方标识的负责人签字栏，每栏独立列出，抄录当地角色栏题和在该栏能看到的实际签名(signed)、确实空白(blank)或看不清(unknown)。"
    "内部修订记录的编制、校对、审核、标准化、批准（包括横杠、空白行）不是供需双方责任签字栏；遇有分区不清的栏，不推测归属，slots_complete=false。"
    "只列真实印迹：controlled_stamp 抄印内受控标识；contract_seal 须能同时抄出本地供方签署栏标题和同栏合同章文字；"
    "确认存在疑似印迹但章内不可辨才列 unreadable_stamp。水印、印刷商标、空白盖章处、未定位或读取失败不是疑似印章。每项给包括标识和填写处的紧框，"
    "bbox=[x0,y0,x1,y1]相对本页0到1。某类区域太小/太糊或没查完，该类 complete=false，不能填空数组冒充未设。"
)

OFFICE_FIELDS = {
    "controlled": "文件上有实际盖的受控章。",
    "contract": "供方签署栏上盖有合同章。",
    "unreadable_imprint": "确实存在疑似印迹图形而印内标识不可辨。没有定位到印迹不算。",
    "blank": "明确的供方或需方责任签署栏已设但实际空白未签；内部修订会签栏不算。",
    "supplier": "明确的供方负责人签署栏有实际签字（不是内部修订会签人）。",
    "customer": "明确的需方负责人签署栏有实际签字（不是内部修订会签人）。",
}

IMPRINT_ROLES = ("controlled", "contract")
SIGNATURE_ROLES = ("supplier", "customer")

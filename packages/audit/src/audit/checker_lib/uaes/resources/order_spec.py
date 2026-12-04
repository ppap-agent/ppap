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


# party_slots answers one question per page: is a responsibility slot labelled for the supplier or the customer set
# here (present), not set here (absent), or not clear (unclear)? Only "absent" lets the page show that none is set.
_PAGE = {
    "type": "object",
    "properties": {
        "page": {"type": "integer"},
        "party_slots": {"type": "string", "enum": ["present", "absent", "unclear"]},
        "seals_complete": {"type": "boolean"},
        "objects": {"type": "array", "items": _OBJECT},
    },
    "required": ["page", "party_slots", "seals_complete", "objects"],
    "additionalProperties": False,
}


PAGE_INVENTORY_SCHEMA = {"type": "object", "properties": {"pages": {"type": "array", "items": _PAGE}}, "required": ["pages"], "additionalProperties": False}


PAGE_INVENTORY_PROMPT = (
    "逐张观察这些订货规范原页，转写原页已有的签署栏与印迹，不判定合规。图像顺序对应原页号：{pages}。"
    "每页先回答 party_slots：本页设有标明供方或需方（供方、供应商、Supplier、需方、采购方、顾客、客户、Customer、UAES 等）的负责人签字栏，填present，"
    "并在objects里每栏独立列出，抄录当地角色栏题和在该栏能看到的实际签名(signed)、确实空白(blank)或看不清(unknown)；"
    "本页没有这类签字栏，填absent，objects里不列签署栏；看不清或拿不准，填unclear。"
    "内部修订记录的编制、校对、审核、标准化、批准（包括横杠、空白行）不是供需双方责任签字栏，页上只有这类栏时填absent；遇有分区不清、不能确定归属的栏，不推测归属，填unclear。"
    "只列真实印迹：controlled_stamp 抄印内受控标识；contract_seal 须能同时抄出本地供方签署栏标题和同栏合同章文字；"
    "确认存在疑似印迹但章内不可辨才列 unreadable_stamp。水印、印刷商标、空白盖章处、未定位或读取失败不是疑似印章。每项给包括标识和填写处的紧框，"
    "bbox=[x0,y0,x1,y1]相对本页0到1。印迹区域太小/太糊或没查完，seals_complete=false，不能填空数组冒充未盖。"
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

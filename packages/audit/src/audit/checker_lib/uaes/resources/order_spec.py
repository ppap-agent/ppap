"""Read-only role labels and field requests for order specification originals."""

from typing import Literal

from pydantic import Field

from audit.models import ModelObservation

# Facts, not a verdict: per-page coverage and located objects. A revision table has different signers.
SIGNER_LABELS = {"supplier_slot": ("供方", "供应商", "supplier"), "customer_slot": ("需方", "采购方", "顾客", "客户", "customer", "purchaser", "uaes", "联合汽车电子")}


class _Mark(ModelObservation):
    label: str
    bbox: list[float] = Field(min_length=4, max_length=4)


class SignatureSlot(_Mark):
    kind: Literal["supplier_slot", "customer_slot"]
    state: Literal["signed", "blank", "unknown"]


class Imprint(_Mark):
    kind: Literal["controlled_stamp", "contract_seal", "unreadable_stamp"]
    state: Literal["visible", "unknown"]


class OrderPage(ModelObservation):
    page: int
    party_slots: Literal["present", "absent", "unclear"]
    seals_complete: bool
    objects: list[SignatureSlot | Imprint]


class PageInventory(ModelObservation):
    pages: list[OrderPage]


class CropObservation(ModelObservation):
    visible: bool | None


PAGE_INVENTORY_PROMPT = (
    "逐张观察这些订货规范原页，转写原页已有的签署栏与印迹，不判定合规。图像顺序对应原页号：{pages}。"
    "每页先回答 party_slots：本页设有标明供方或需方（供方、供应商、Supplier、需方、采购方、顾客、客户、Customer、UAES 等）的负责人签字栏，填present，"
    "并在objects里每栏独立列出，抄录当地角色栏题和在该栏能看到的实际签名(signed)、确实空白(blank)或看不清(unknown)；"
    "本页没有这类签字栏，填absent，objects里不列签署栏；看不清或拿不准，填unclear。"
    "内部修订记录的编制、校对、审核、标准化、批准（包括横杠、空白行）不是供需双方责任签字栏，页上只有这类栏时填absent；遇有分区不清、不能确定归属的栏，不推测归属，填unclear。"
    "只列真实印迹（含实体印章及红/粉色框“受控”“CONTROLLED”“EN 受控”“EN CONTROL”等半透明电子受控章），印迹的 state 只能填 visible 或 unknown，非受控和 UNCONTROLLED 不是受控标识。"
    "controlled_stamp 抄印内受控标识（与表格线或工程图线条叠压但受控标识可辨认的，仍填 controlled_stamp 且 state=visible）；contract_seal 须能同时抄出本地供方签署栏标题和同栏合同章文字；"
    "确认存在疑似印迹图形但章内标识本身不可辨才列 unreadable_stamp。斜排账号/姓名背景水印、印刷商标、空白盖章处、未定位或读取失败不是疑似印章。每项给包括印章外框、标识和填写处的紧框，"
    "bbox=[x0,y0,x1,y1]相对本页0到1。已查完本页全部印迹（包括与工程图叠压但已列出的印迹）时 seals_complete=true；印迹未查完或存在无法确认是否盖印的区域时 seals_complete=false，不能填空数组冒充未盖。"
)

OFFICE_FIELDS = {
    "controlled": "文件上有实际盖的受控章。",
    "contract": "供方签署栏上盖有合同章。",
    "unreadable_imprint": "确实存在疑似印迹图形而印内标识不可辨。没有定位到印迹不算。",
    "blank": "明确的供方或需方责任签署栏已设但实际空白未签；内部修订会签栏不算。",
    "supplier_slot": "文件版式设有明确的供方（供应商）责任签署栏；内部修订会签栏不算。",
    "customer_slot": "文件版式设有明确的需方（客户/采购方）责任签署栏；内部修订会签栏不算。",
    "supplier": "明确的供方负责人签署栏有实际签字（不是内部修订会签人）。",
    "customer": "明确的需方负责人签署栏有实际签字（不是内部修订会签人）。",
}

"""Native headings, form roles and same-round documents used by this leaf."""

FORMATS = frozenset({".pdf", ".xls", ".xlsm", ".xlsx", ".docx"})
AREAS = ("流转记录", "试装结论", "检验结论")
ROUTING_AREA = "流转记录"
FLOW = ("流程结束", "流程完成")
CHOICES = (("试装结论", "通过", "未通过"), ("检验结论", "合格", "不合格"))
ROLES = ("工艺", "质量", "项目")
CUSTOMER_HEADINGS = ("uaes", "uaes侧", "uaes签字", "uaes会签", "客户签字")
SUPPLIER_HEADINGS = ("供应商", "供应商侧", "供应商签字", "供应商会签")
PART_LABELS = ("试装零件号", "零件号", "零件编号", "件号", "PartNo", "PartNumber")
COUNTERPART_KINDS = ("零件提交保证书", "PSW")
COUNTERPART_LABELS = ("客户零件号", "CustPartNumber", "Cust.PartNumber", "Customer Part Number")
BASELINE_KINDS = ("送审件号基准", "关联件号基准")
BASELINE_LABELS = ("送审件号", "送审零件号", "本次提交的零件号", "本次提交件号", "件号基准", *PART_LABELS)

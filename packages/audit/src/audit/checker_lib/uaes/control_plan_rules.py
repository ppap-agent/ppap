"""Static roles and criteria for control plan."""

from __future__ import annotations

from audit.proofs import (
    SearchCriterion,
    SearchRole,
)

NAMES = ("CP产品特性", "CP过程特性")

SPECIFICATION = "CP规格公差"

CHARACTERISTIC_FIELDS = (*NAMES, SPECIFICATION)

CAPABILITY = ("spc", "控制图", "cpk", "ppk", "x-r", "x̄-r", "xbar", "均值极差", "单值移动极差", "i-mr")

CARRIERS = ("批次号", "批号", "炉号", "序列号", "流水号", "条码", "条形码", "二维码", "流转卡", "随工单", "lotno", "lotnumber", "batchno", "batchnumber", "serialno", "serialnumber")

MARK_REQUIREMENT = "在“特性类型”“特殊特性”或“特殊特性分类”列下填写特性标记，“/”不算特性标记"

CP1_QUOTE = "两种方式均不满足则不通过。"

CP4_QUOTE = "没有相应列，或列下无特性标记，均不通过。"

_RESOURCES = SearchCriterion(
    {
        "CP设备工装": SearchRole("equipment", CP1_QUOTE, "按方式1在机器/装置/夹具/工装列逐工序填写生产资源"),
        "CP生产资源信息": SearchRole("resources", CP1_QUOTE, "按方式2另设独立的生产资源列并逐工序填写"),
    },
    one_of=SearchRole("resource-alternatives", CP1_QUOTE, "在机器/装置/夹具/工装列或独立的生产资源列逐工序填写。有设备的写设备，纯手工作业可写手工、工作台、目视工位、/ 或 N/A"),
)

ANALYSIS = ("评价测量技术", "CP频率", "CP控制方法")

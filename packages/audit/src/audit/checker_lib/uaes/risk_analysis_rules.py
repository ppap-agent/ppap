"""Static roles and criteria for risk analysis."""

from __future__ import annotations

from decimal import Decimal

from audit.proofs import (
    BoundsCriterion,
    SearchCriterion,
    SearchRole,
)

_LESSON = "PFMEA 必须体现“经验教训”作为输入"

_REVISION = "其中至少一条记录须同时写明版本号、修改日期、修改内容描述与修改人"

_HISTORY = SearchCriterion(
    {
        "lesson": SearchRole("lesson-citation:input", _LESSON, "在表头、附录、变更履历或修订说明中引用历史问题、客户抱怨、过往失效案例或类似产品问题，写明具体的问题、批次或产品"),
        "revision": SearchRole("revision-record:history", _REVISION, "设修改记录或变更履历（独立工作表、末页表尾或表头履历块均可），至少一条记录同时写明版本号、修改日期、修改内容描述与修改人"),
    }
)

_INITIAL_SCORE = BoundsCriterion(unit="分", lower=Decimal(1), upper=Decimal(10), integer_only=True, require_number=True)

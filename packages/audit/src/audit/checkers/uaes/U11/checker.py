"""UAES sample history. Verify the change table and the completeness of each delivery record."""

from audit.checker_lib.uaes.resources.sample_history import CHANGE, DELIVERY, DIMENSIONS, FIELDS
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDER_WORDS
from audit.clauses import clause
from audit.proofs import (
    DeliveryRecord,
    FormColumns,
    NonEmptyExpect,
)

_FORMATS = frozenset({".xlsx", ".xlsm", ".xls", ".pdf", ".docx"})

_VALUE_RULE = "有列但有效行内留空或填占位词的，按该行缺项判不通过。"
_REQUIRED_VALUE = NonEmptyExpect(blank_tokens=(*PLACEHOLDER_WORDS, *sorted(HOLLOW)))


@clause("SSH:1", title="工程更改一览表及五个字段", formats=_FORMATS, obligations=FormColumns(form=CHANGE, columns=FIELDS))
def required_columns() -> None:
    return None


@clause("SSH:2", title="送样五维度齐全有效与时间轴", formats=_FORMATS, obligations=DeliveryRecord(form=DELIVERY, changes=CHANGE, columns=DIMENSIONS, required=_REQUIRED_VALUE, condition=_VALUE_RULE))
def required_values_and_dates() -> None:
    return None

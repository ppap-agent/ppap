"""An observed zero or false flag retains its actual original value."""

from audit.checker_lib.uaes.evidence import OriginalReads
from documents.original import Original


def test_structured_witness_retains_zero_and_false(tmp_path):
    reads = OriginalReads(Original("document-version", tmp_path / "original.xlsx"))
    reads.record({"kind": "xlsx_cell", "sheet": "sheet", "cell": "A1"}, 0)
    reads.record({"kind": "xlsx_cell", "sheet": "sheet", "cell": "A2"}, False)
    assert [item.excerpt for item in reads.evidence.sources] == ["0", "False"]

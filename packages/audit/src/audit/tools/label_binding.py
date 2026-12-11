"""Bind a printed form tag to its inline value without treating surrounding prose as a tag."""

import re
from collections.abc import Collection
from dataclasses import dataclass

from audit.engine.rule_engine.fluent import Cell, Sheet
from audit.evidence import cell_locator
from audit.tools.compare import compact
from audit.tools.locate import source_title_location
from audit.tools.read import located_text


@dataclass(frozen=True, slots=True)
class LabelBinding:
    # None: the printed label did not supply an inline value. The caller may consult its declared adjacent field.
    inline: str | None

    def located(self, sheet: Sheet, label: Cell) -> tuple[Cell, object]:
        """Return the written inline field or the immediately adjacent value past a merged header."""
        if self.inline is not None:
            return label, self.inline
        merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, label.row_index, label.col_index)
        cell = sheet.cell(label.row_index, (merge.max_col if merge else label.col_index) + 1)
        return cell, cell.value()


def bind_label(raw: object, aliases: Collection[str]) -> LabelBinding | None:
    """Every printed language must name the same role. A colon binds only the remainder of that line."""
    text = str(raw if raw is not None else "").strip()
    wanted = {compact(alias) for alias in aliases}
    if compact(text) in wanted:
        return LabelBinding(None)
    values = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = re.split("[:：]", line, maxsplit=1)
        if compact(parts[0]) not in wanted:
            return None
        if len(parts) == 2 and parts[1].strip():
            values.add(parts[1].strip())
    return LabelBinding(next(iter(values), None)) if text and len(values) <= 1 else None


def bound_title(data: dict, titles: Collection[str]) -> tuple[dict, str] | None:
    """Resolve the document's own heading and preserve its literal written content for the caller."""
    location = source_title_location(data, titles)
    if location is None:
        return None
    if "table" in location:
        if "row" not in location:
            return {"kind": "xlsx_cell", "sheet": location["table"], "cell": "A1"}, str(location["table"])
        location = cell_locator(data["source"]["format"], location["table"], location["row"], location["column"]).model_dump(mode="json")
    return next(((loc, text) for text, loc in located_text(data) if loc == location), None)


def named_membership(
    form, name: str, *, included: tuple[str, ...], excluded: tuple[str, ...], scopes: tuple[str, ...], negative_predicates: tuple[str, ...], witness, excluded_witness=None
) -> bool | None:
    """Read a named member from explicit lists and exact subject+predicate statements.
    A missing assertion or contradictory assertions cannot establish either polarity."""
    target = compact(name)

    def contains(value):
        return any(compact(member) == target for member in re.split(r"[、;；\n]", value))

    def cite_exclusion(value, locator, excerpt):
        if excluded_witness is not None and contains(value):
            excluded_witness(locator, excerpt)

    yes = any(map(contains, form.field_values(included, witness)))
    no = any(map(contains, form.field_values(excluded, witness, bind=cite_exclusion)))
    negatives = {target + compact(predicate) for predicate in negative_predicates}
    for text, loc in form.entries:
        for sentence in re.split(r"[；;。\n]", text):
            words = compact(sentence)
            label, delim, statement = words.partition(":")
            if words in negatives or delim and label in scopes and statement in negatives:
                no = True
                witness(loc, sentence)
                if excluded_witness is not None:
                    excluded_witness(loc, sentence)
    return None if yes == no else yes

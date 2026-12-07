"""Read the routing record, marked decisions, signatories and part numbers on a trial assembly form."""

from __future__ import annotations

import re
from collections import defaultdict

from documents.original import Original
from openpyxl.utils.cell import coordinate_to_tuple

from audit.checker_lib.source_facts import UnknownFact
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDERS
from audit.contracts import EvidenceSource
from audit.evidence import cell_locator, read_cell
from audit.tools.compare import compact
from audit.tools.read import FormText, located_text

SELECTED = "☑✓√✔■"
UNSELECTED = "□☐"
TRADITIONAL = str.maketrans({"結": "结", "書": "书", "論": "论", "檢": "检", "驗": "验", "裝": "装", "過": "过", "記": "记", "錄": "录", "轉": "转"})
_ORDINAL = re.compile(r"^\(?\d+[.、)]")


def _marks(text: str, positive: str, negative: str) -> tuple[bool, bool]:
    """Whether a mark right before or after each option selects it in `text`.

    The negative option writes the positive one ("未通过" holds "通过"), so the positive one is looked
    for only outside the negative one: "未通过√" selects 未通过 alone. Options written box-first
    ("□通过 ☑未通过") take only the mark before them, and box-last ones only the mark after them."""
    text = "".join(str(text).split())
    marks = f"[{SELECTED}]"
    boxes = SELECTED + UNSELECTED
    before, after = text[:1] in boxes, text[-1:] in boxes
    if before == after:
        before = after = True

    def marked(option: str, written: str) -> bool:
        term = re.escape(option)
        return bool(before and re.search(f"{marks}{term}", written) or after and re.search(f"{term}{marks}", written))

    return marked(positive, text.replace(negative, "\0")), marked(negative, text)


def folded(text: str) -> str:
    """Item 2's normalisation: width, case, traditional spellings, and every separator dropped."""
    return re.sub(r"[\W_]+", "", compact(str(text).translate(TRADITIONAL)))


# TA:1 allows width, spaces and hyphens only. Do not change case, underscore,
# slashes, or strip other punctuation (and do not NFKC-fold unrelated symbols).
_WIDTH = str.maketrans({c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)})


def part_key(value: str) -> str:
    return re.sub(r"[\s\-‐‑]+", "", value.translate(_WIDTH))


def labelled_identifiers(doc: Original, aliases: tuple[str, ...], reads: OriginalReads) -> dict[str, list[EvidenceSource]]:
    """An inline labelled value or the cell directly right of its (possibly merged) label."""
    accepted = {compact(label).rstrip(".") for label in aliases}
    values: dict[str, list[EvidenceSource]] = defaultdict(list)

    def split(text):
        label, _, value = str(text or "").replace("：", ":").partition(":")
        labels = {compact(t).rstrip(".") for t in re.split(r"[/／\n]+", label) if t.strip()}
        return bool(labels) and labels <= accepted, value.strip()

    def take(value, source):
        if not value or not part_key(value) or compact(value) in PLACEHOLDERS | HOLLOW or split(value)[0]:
            raise UnknownFact("有件号栏未能读到明确的件号")
        values[value].append(source)

    data = doc.snapshot

    def observed(table, row, column):
        fact = read_cell(table, row, column)
        location = cell_locator(data["source"]["format"], table["id"], row, column).model_dump(mode="json")
        if bbox := fact.get("source", {}).get("bbox"):
            location["bbox"] = bbox
        source = reads.record(location, fact.get("value"), doc.file_version_id)
        if fact.get("state") != "known":
            raise UnknownFact("原件单元格含未算出的公式、图像或读取不确定性。")
        return fact.get("value"), source

    for table in data.get("tables", ()):
        for address, cell in table["cells"].items():
            if cell.get("anchor", address) != address:
                continue
            matches, inline = split(cell.get("value"))
            if not matches:
                continue
            row, col = coordinate_to_tuple(address)
            _, source = observed(table, row, col)
            if not inline:
                merge = next((m for m in table.get("merges", ()) if (m[0], m[1]) == (row, col)), None)
                col = (merge[3] if merge else col) + 1
                if col <= table["cols"]:
                    raw, source = observed(table, row, col)
                    inline = str(raw or "").strip()
            take(inline, source)
    body = {key: data.get(key, []) for key in ("paragraphs", "pages")}
    for value, location in located_text(body):
        for line in value.splitlines():
            matches, inline = split(line)
            if matches and inline:
                take(inline, reads.record(location, line, doc.file_version_id))
    return values


def _role(label: str, roles: tuple[str, ...], *, party_prefix: str) -> str | None:
    # The supplier's signature must not stand in for a customer engineer.
    word = re.split("[:：]", label)[0]
    word = folded(word).removeprefix(party_prefix)
    for name in roles:
        if re.fullmatch(re.escape(name) + r"(?:工程师(?:签字|签名|确认|会签)?|签字|签名|确认|会签)", word):
            return name
    return None


class FormMarks:
    """Facts found in the labelled areas. Keep concurrent and repeated choices distinguishable."""

    def __init__(
        self,
        text: FormText,
        reads: OriginalReads,
        *,
        sections: tuple[str, ...],
        states: tuple[str, ...],
        state_section: str,
        choices: tuple[tuple[str, str, str], ...],
        roles: tuple[str, ...],
        party_prefix: str,
        party_headings: tuple[str, ...],
        other_party_headings: tuple[str, ...],
    ):
        self.sections, self.states, self.state_section = sections, states, state_section
        self.choices = {label: (positive, negative) for label, positive, negative in choices}
        self.role_names = roles
        self.party_prefix = party_prefix
        self.party_headings = frozenset(party_headings)
        self.other_party_headings = frozenset(other_party_headings)
        terms = "|".join(re.escape(word) for pair in self.choices.values() for word in pair)
        self.option_row = re.compile(rf"(?:{terms}|[{SELECTED}{UNSELECTED}/、,;()])+")
        self.text = text
        self.reads = reads
        self.areas: set[str] = set()
        self.flow: set[str] = set()
        self.picks: dict[str, set[tuple[bool, bool]]] = defaultdict(set)
        self.roles: set[str] = set()
        self.choice_sources: dict[str, list[EvidenceSource]] = defaultdict(list)
        for source_rows in text.rows_by_part().values():
            self._read_part([source_rows[position] for position in sorted(source_rows)])

    def _read_part(self, rows: list[list[tuple[str, dict]]]) -> None:
        area, side = "", ""
        next_choice: str | None = None
        for row in rows:
            choice: str | None = None
            option_parts: list[str] = []
            option_sources: list[EvidenceSource] = []
            for value, loc in row:
                value_key = folded(value)
                field = _ORDINAL.sub("", compact(value.translate(TRADITIONAL)))
                heading = field.split(":", 1)[0]
                label = next((name for name in self.sections if heading == name or heading.startswith(name) and self.option_row.fullmatch(heading[len(name) :])), None)
                if label:
                    if choice:
                        self._record_choice(choice, option_parts, option_sources)
                    next_choice = None
                    area = label
                    self.areas.add(label)
                    self.reads.record(loc, value)
                    choice = label if label in self.choices else None
                    option_parts = []
                    option_sources = []
                if choice:
                    option_parts.append(field[len(label) :].lstrip(":") if label else value)
                    option_sources.append(self.reads.record(loc, value))
                elif area == self.state_section:
                    for state in self.states:
                        if state in value_key:
                            self.flow.add(state)
                            self.reads.record(loc, value)
                # A standalone party heading sets the signer side for the following columns.
                if value_key in self.other_party_headings:
                    side = "supplier"
                elif value_key in self.party_headings:
                    side = "customer"
                role = _role(value, self.role_names, party_prefix=self.party_prefix)
                if role and (side != "supplier" or value_key.startswith(self.party_prefix)):
                    self.roles.add(role)
                    self.reads.record(loc, value)
            if choice:
                next_choice = None if self._record_choice(choice, option_parts, option_sources) else choice
            elif next_choice:
                # Accept a separate option row only immediately below its label.
                # A checkbox in an unrelated row or a labelled remark does not select this field.
                values = [value for value, _ in row]
                if self._record_choice(next_choice, values, ()):
                    self.choice_sources[next_choice].extend(self.reads.record(loc, value) for value, loc in row)
                next_choice = None

    def _record_choice(self, label: str, parts: list[str], sources) -> bool:
        positive, negative = self.choices[label]
        value = compact("".join(parts).translate(TRADITIONAL))
        if not value or not self.option_row.fullmatch(value):
            return False
        self.picks[label].add(_marks(value, positive, negative))
        self.choice_sources[label].extend(sources)
        return True

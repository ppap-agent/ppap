"""Compare independent readings of the same piece, without using the form's cached percentages."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

from documents.table.address import ref

from audit.checker_lib.uaes.measurement_comparison import ComparisonRow, ComparisonTable, SampleColumn, reading_sources
from audit.contracts import EvidenceSource
from audit.proofs import ClauseProof, Met, PointOutcome, SignedForm, Undetermined, UnreadGap, observed_defect
from audit.tools.audit_ir import Read, Unread
from audit.tools.compare import compact
from audit.tools.read import blank, decimal_value


def _number(field: Read | Unread | None) -> Decimal | None:
    if not isinstance(field, Read) or "%" in str(field.raw):
        return None
    value = decimal_value(field.raw)
    return value if value is not None and abs(value.adjusted()) <= 308 else None


def _width(row: ComparisonRow) -> Decimal | None:
    upper, lower, width = (_number(row.tolerances.get(key)) for key in ("upper", "lower", "width"))
    if upper is not None and lower is not None:
        derived = upper - lower
        # The cached width may carry binary noise from subtracting the two limits.
        if width is not None and abs(derived - width) > abs(derived) * Decimal("1e-12"):
            return None
        width = derived
    return width if width is not None and width > 0 else None


def _piece(column: SampleColumn) -> str:
    field = column.piece
    if not isinstance(field, Read):
        return ""
    number = _number(field)
    if number is not None:
        return str(int(number)) if number > 0 and number == int(number) else ""
    text = compact(field.raw)
    return "" if text in {"", "-", "/", "n/a"} else text


def _percentage(delta: Decimal, width: Decimal, limit: int) -> str:
    percent = delta * 100 / width
    rounded = f"{percent:.2f}"
    if Decimal(rounded) == limit and delta * 100 != width * limit:
        return f"{percent.normalize()}%"
    if Decimal(rounded) == 0 and delta:
        return f"{percent.normalize()}%"
    return rounded.rstrip("0").rstrip(".") + "%"


def _template_gap(table: ComparisonTable, rule: SignedForm) -> str:
    names = [compact(label.excerpt) for label in table.form_labels]
    forms = {code for text in names for code in re.findall(r"f[-_]?pu[-_]?(\d+)", text)}
    versions = {version for text in names for version in re.findall(r"(?:v|version|rev|版本|版次)[:._-]?v?(\d+(?:\.\d+)?)", text)}
    if forms - {rule.form_number} or versions - {str(rule.revision), f"{rule.revision:02d}"}:
        return f"原件标明的表号或版本与联电 {rule.form} 不符，请核对适用要求"
    labels = [compact(label.excerpt) for label in table.difference_labels]
    thresholds = {Decimal(rate) for text in labels for rate in re.findall(r"(\d+(?:\.\d+)?)%", text)}
    if thresholds - {rule.maximum_percent}:
        return f"原件明示的测量差异限值与联电 {rule.form} 不符，请核对适用要求"
    if forms and versions:
        return ""
    roles = table.roles
    equivalent = (
        roles.intersection({"serial", "feature"})
        and ("width" in roles or {"upper", "lower"} <= roles)
        and {"UAES", "供应商"} <= roles
        and thresholds
        and any(re.search(r"最大|上限|不超过|≤|max", text) for text in labels)
    )
    return "" if equivalent else f"未能确认联电 {rule.form} 表号和版本，且等效表头信息不全，请核对表式"


@dataclass(frozen=True)
class _Measurement:
    row: ComparisonRow
    column: SampleColumn
    reading: Read | Unread

    def describe(self) -> str:
        value = self.reading
        raw = ("空白" if blank(value.raw) else str(value.raw)) if isinstance(value, Read) else "未读清"
        return f"{self.column.side} {ref(self.row.number, self.column.column)}={raw}"


def prove_comparison(tables: tuple[ComparisonTable | Unread, ...], rule: SignedForm) -> ClauseProof | None:
    if not tables:
        return None
    outcomes: list[PointOutcome] = []
    sources: list[EvidenceSource] = []
    details: list[Met] = []
    valid = exceeded = boundary = missing = 0

    def gap(scope: str, reason: str, witnesses: tuple[EvidenceSource, ...] = ()) -> None:
        outcomes.append(Undetermined(gap=UnreadGap(point_id="measurement", scope_label=scope, reason=reason, sources=witnesses)))

    # Repeated headings can split the pieces, or even the two sides, across blocks.
    # Only the same dimension inside an open report can share a sample count.
    dimensions: dict[tuple[str, int, str, tuple[str, ...]], list[tuple[ComparisonTable, ComparisonRow]]] = defaultdict(list)
    blocks = Counter((table.name, table.section) for table in tables if isinstance(table, ComparisonTable))
    incomplete: set[tuple[str, int]] = set()
    unread_table = False
    for table in tables:
        if isinstance(table, Unread):
            gap("测量对标", table.reason)
            unread_table = True
            continue
        scope = (table.name, table.section)
        sources.extend((*table.header, *table.form_labels))
        if problem := _template_gap(table, rule):
            gap(f"{table.name} 测量对标", problem, (*table.form_labels, *table.header))
            incomplete.add(scope)
            continue
        if not table.rows or not table.columns:
            gap(table.name, "未能确定逐件对比区的零件编号或约定尺寸", table.header)
            incomplete.add(scope)
            continue
        if table.partial:
            gap(table.name, "逐件对比区未完整读出或零件编号未能归属双方，需核对配对范围", table.header)
            incomplete.add(scope)
        for row in table.rows:
            if not row.serial and (not any(row.feature_key) or (blocks[scope] > 1 and "serial" in table.roles)):
                gap(f"{table.name} 第{row.number}行", "未能确认读数对应的尺寸或序号", (*table.header, *row.features, *reading_sources(row.readings)))
                incomplete.add(scope)
                continue
            dimensions[(*scope, row.serial, row.feature_key)].append((table, row))

    counted: set[tuple[EvidenceSource, ...]] = set()
    samples: dict[tuple[str, int], tuple[set[str], tuple[EvidenceSource, ...]]] = {}
    for (name, section, serial, _), segments in dimensions.items():
        first = segments[0][1]
        location = f"{name} 序号{serial}" if serial else f"{name} 第{first.number}行"
        header = tuple(dict.fromkeys(source for table, _row in segments for source in table.header))
        features = tuple(source for _table, row in segments for source in row.features)
        limits = tuple(field.source for _table, row in segments for field in row.tolerances.values() if isinstance(field, Read) and not blank(field.raw))
        sources.extend(features)
        cells = [_Measurement(row, col, field) for table, row in segments for col, field in zip(table.columns, row.readings, strict=True)]
        keys = [(cell.column.side, _piece(cell.column)) for cell in cells]
        counts = Counter(keys)
        indices = {key: i for i, key in enumerate(keys)}
        pairs = [(piece, i, indices["供应商", piece]) for i, (side, piece) in enumerate(keys) if side == "UAES" and piece and counts["UAES", piece] == counts["供应商", piece] == 1]
        paired = {index for _, left, right in pairs for index in (left, right)}
        unmatched = [cell for i, cell in enumerate(cells) if i not in paired]
        if unmatched:
            seen = "、".join(cell.describe() for cell in unmatched)
            unmatched_sources = reading_sources(tuple(cell.reading for cell in unmatched))
            gap(location, f"测量方或零件编号缺失、重复或两侧不同，无法配对，偏差率待核实（{seen}）", (*header, *features, *unmatched_sources))

        bounds = {(_width(row), _number(row.tolerances.get("upper")), _number(row.tolerances.get("lower"))) for _, row in segments}
        if len(bounds) > 1:
            gap(location, "分段记录的公差不能确认一致，无法按同一尺寸合并配对", (*header, *features, *limits))
        elif not unmatched and not unread_table and (name, section) not in incomplete and header not in counted:
            counted.add(header)
            if len(pairs) < rule.minimum:
                outcomes.append(observed_defect("sample-count", f"双方各至少测量 {rule.minimum} 件", f"{location}仅列出 {len(pairs)} 件，缺测", rule.sample_quote, (*header, *features)))
            else:
                pieces = {piece for piece, _, _ in pairs}
                prior, prior_header = samples.setdefault((name, section), (pieces, header))
                if prior != pieces:
                    changed = "、".join(sorted(prior ^ pieces))
                    gap(location, f"不同尺寸列出的零件编号不一致（{changed}），请核对同批约定的逐件测量范围", (*prior_header, *header, *features))

        equal_cells: set[int] = set()
        for piece, left, right in pairs:
            a, b = cells[left].reading, cells[right].reading
            place = f"{location} 第{piece}件"
            readings = f"{cells[left].describe()}，{cells[right].describe()}"
            witnesses = tuple(val.source for val in (a, b) if isinstance(val, Read))
            if len(bounds) > 1 and cells[left].row is not cells[right].row:
                gap(place, f"分段公差不同，无法确认同一尺寸（{readings}）", (*witnesses, *limits))
                continue
            if any(isinstance(val, Read) and blank(val.raw) for val in (a, b)):
                missing += 1
                outcomes.append(observed_defect("missing-measurement", "同件同尺寸填写双方实测值", f"{place}缺测（{readings}）", rule.sample_quote, witnesses))
                if not any(isinstance(val, Unread) for val in (a, b)):
                    continue
            x, y = _number(a), _number(b)
            if x is None or y is None:
                gap(place, f"实测值无法确认，偏差率待核实（{readings}）", witnesses or (*header, *features))
                continue
            delta = abs(x - y)
            result = f"{readings}，绝对差 {delta}"
            width = _width(cells[left].row)
            if width is None:
                gap(place, f"公差带宽度不明、非正或与上下限不符，偏差率待核实（{result}）", (*witnesses, *limits))
                continue
            valid += 1
            over = delta * 100 > width * rule.maximum_percent
            exceeded += over
            boundary += delta * 100 == width * rule.maximum_percent
            if delta:
                mark = "，超限，请双方共同查因" if over else ""
                detail = f"{place}，{result}，公差带宽度 {width}，偏差率 {_percentage(delta, width, rule.maximum_percent)}{mark}"
                # The comparison is complete even if the difference requires investigation.
                details.append(Met(point_id=f"measurement-difference:{valid}", witnesses=(*witnesses, *limits), summary=detail))
            else:
                equal_cells.update((left, right))
        if equal_cells:
            sources.extend(reading_sources(tuple(cells[i].reading for i in sorted(equal_cells))))
            sources.extend(limits)
    if not valid and not missing:
        return ClauseProof.from_points(outcomes, sources)
    summary = f"测量对标有效 {valid} 对，其中 {exceeded} 对大于 {rule.maximum_percent}%，{boundary} 对恰为 {rule.maximum_percent}%"
    if missing:
        summary += f"，另有 {missing} 对缺测"
    if valid:
        outcomes.append(Met(point_id="measurement-pairs", witnesses=tuple(dict.fromkeys(sources)), summary=summary))
        outcomes.extend(details)
    return ClauseProof.from_points(outcomes, dict.fromkeys(sources), notes=(summary, *(item.summary for item in details)))

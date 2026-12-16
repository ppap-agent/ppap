"""Compare independent readings of the same piece, without using the form's cached percentages."""

import re
from collections import Counter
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
    if forms - {"166"} or versions - {"02", "2"}:
        return "原件标明的表号或版本与联电 F-PU-166 V02 不符，请核对适用要求"
    labels = [compact(label.excerpt) for label in table.difference_labels]
    thresholds = {Decimal(rate) for text in labels for rate in re.findall(r"(\d+(?:\.\d+)?)%", text)}
    if thresholds - {rule.maximum_percent}:
        return "原件明示的测量差异限值与联电 F-PU-166 V02 不符，请核对适用要求"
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
    return "" if equivalent else "未能确认联电 F-PU-166 V02 表号和版本，且等效表头信息不全，请核对表式"


def prove_comparison(tables: tuple[ComparisonTable | Unread, ...], rule: SignedForm) -> ClauseProof | None:
    if not tables:
        return None
    outcomes: list[PointOutcome] = []
    sources: list[EvidenceSource] = []
    details: list[Met] = []
    valid = exceeded = boundary = missing = 0

    def gap(scope: str, reason: str, witnesses: tuple[EvidenceSource, ...] = ()) -> None:
        outcomes.append(Undetermined(gap=UnreadGap(point_id="measurement", scope_label=scope, reason=reason, sources=witnesses)))

    for table in tables:
        if isinstance(table, Unread):
            gap("测量对标", table.reason)
            continue
        sources.extend((*table.header, *table.form_labels))
        if problem := _template_gap(table, rule):
            gap(f"{table.name} 测量对标", problem, (*table.form_labels, *table.header))
            continue
        if not table.rows or not table.columns:
            gap(table.name, "未能确定逐件对比区的零件编号或约定尺寸", table.header)
            continue
        if table.partial:
            gap(table.name, "逐件对比区未完整读出或零件编号未能归属双方，需核对配对范围", table.header)
        keys = [(col.side, _piece(col)) for col in table.columns]
        counts = Counter(keys)
        indices = {key: i for i, key in enumerate(keys)}
        pairs = [(piece, i, indices["供应商", piece]) for i, (side, piece) in enumerate(keys) if side == "UAES" and piece and counts["UAES", piece] == counts["供应商", piece] == 1]
        paired = {index for _, left, right in pairs for index in (left, right)}
        unmatched = [i for i in range(len(keys)) if i not in paired]
        if not unmatched and not table.partial and len(pairs) < rule.minimum:
            outcomes.append(observed_defect("sample-count", f"双方各至少测量 {rule.minimum} 件", f"{table.name}仅列出 {len(pairs)} 件，缺测", rule.sample_quote, table.header))
        for row in table.rows:
            location = f"{table.name} 序号{row.serial}" if row.serial else f"{table.name} 第{row.number}行"
            limits = tuple(field.source for field in row.tolerances.values() if isinstance(field, Read) and not blank(field.raw))
            equal_cells: set[int] = set()

            def measured(index: int) -> str:
                col = table.columns[index]
                reading = row.readings[index]
                raw = ("空白" if blank(reading.raw) else str(reading.raw)) if isinstance(reading, Read) else "未读清"
                return f"{col.side} {ref(row.number, col.column)}={raw}"

            if unmatched:
                seen = "、".join(measured(i) for i in unmatched)
                unmatched_cells = tuple(row.readings[i] for i in unmatched)
                gap(location, f"测量方或零件编号缺失、重复或两侧不同，无法配对，偏差率待核实（{seen}）", (*table.header, *row.features, *reading_sources(unmatched_cells)))
            width = _width(row)
            for piece, left, right in pairs:
                a, b = row.readings[left], row.readings[right]
                place = f"{location} 第{piece}件"
                readings = f"{measured(left)}，{measured(right)}"
                witnesses = tuple(val.source for val in (a, b) if isinstance(val, Read))
                if any(isinstance(val, Read) and blank(val.raw) for val in (a, b)):
                    missing += 1
                    outcomes.append(observed_defect("missing-measurement", "同件同尺寸填写双方实测值", f"{place}缺测（{readings}）", rule.sample_quote, witnesses))
                    continue
                x, y = _number(a), _number(b)
                if x is None or y is None:
                    gap(place, f"实测值无法确认，偏差率待核实（{readings}）", witnesses)
                    continue
                delta = abs(x - y)
                result = f"{readings}，绝对差 {delta}"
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
            sources.extend(row.features)
            if equal_cells:
                sources.extend(reading_sources(tuple(row.readings[i] for i in sorted(equal_cells))))
                sources.extend(reading_sources(tuple(row.tolerances.values())))
    if not valid and not missing:
        return ClauseProof.from_points(outcomes, sources)
    summary = f"测量对标有效 {valid} 对，其中 {exceeded} 对大于 {rule.maximum_percent}%，{boundary} 对恰为 {rule.maximum_percent}%"
    if missing:
        summary += f"，另有 {missing} 对缺测"
    if valid:
        outcomes.append(Met(point_id="measurement-pairs", witnesses=tuple(dict.fromkeys(sources)), summary=summary))
        outcomes.extend(details)
    return ClauseProof.from_points(outcomes, dict.fromkeys(sources), notes=(summary, *(item.summary for item in details)))

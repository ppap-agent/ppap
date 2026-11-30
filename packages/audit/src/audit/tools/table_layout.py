"""Exact, duplicate-aware selection of a declared physical table."""

from collections.abc import Iterable

from audit.engine.rule_engine.context import ResolvedColumn, ResolvedSection, unable
from audit.engine.rule_engine.fluent import Section, Sheet
from audit.tools.compare import compact
from audit.tools.row_fields import header_roles, split_unit_header


def strict_section(
    sheet: Sheet,
    section_name: str,
    *required: str,
    optional: Iterable[str] = (),
    unit_roles: Iterable[str] = (),
) -> tuple[Section, dict[str, ResolvedColumn]] | None:
    """Resolve one same-row layout on a selected sheet, using its declared column aliases.

    A physically repeated header with the same placements is harmless. Multiple
    positions for one role, overlapping roles in one cell, or incompatible
    header layouts are unresolved. No adjacent row or best-score match can
    supply a missing role.
    """
    spec = sheet.ctx.resource.sections[section_name]
    row_max, col_max = sheet.ws.max_row, sheet.ws.max_column
    if row_max > spec.header_search_max_row or col_max > spec.header_search_max_col:
        raise unable(f"“{sheet.title}”的范围过大，不能确认已读全。")
    names = tuple(dict.fromkeys((*required, *optional)))
    unit_roles = frozenset(unit_roles)
    if not unit_roles.issubset(names):
        raise ValueError("unit roles must belong to the selected columns")
    aliases = {}
    for name in names:
        column = sheet.ctx.resource.columns[name]
        if column.section_name != section_name:
            raise ValueError("column does not belong to the selected section")
        aliases[name] = tuple(compact(spelling) for spelling in column.aliases)

    cells = {}
    for cell in sheet.scan_non_empty(row_min=1, row_max=row_max, col_min=1, col_max=col_max):
        # Read candidate labels only; actual data reads and evidence use Fluent rows below.
        raw = cell.ws.cell(cell.row_index, cell.col_index).value
        if isinstance(raw, str):
            cells[cell.row_index, cell.col_index] = raw

    headers: list[tuple[int, dict[str, str | None]]] = []
    selected: dict[str, int] | None = None
    for index, columns in header_roles(cells, aliases, exact=names, unit_roles=unit_roles):
        found: dict[str, set[int]] = {}
        for column_number, roles in columns.items():
            for role in roles:
                found.setdefault(role, set()).add(column_number)
        if not all(name in found for name in required):
            continue
        if any(len(positions) != 1 for positions in found.values()) or any(len(roles) != 1 for roles in columns.values()):
            raise unable(f"“{sheet.title}”第{index}行列名重复或栏位角色不唯一。")
        positions = {name: next(iter(columns)) for name, columns in found.items()}
        if selected is not None and selected != positions:
            raise unable(f"“{sheet.title}”第{index}行与之前的表头列位置有冲突，不能唯一定位。")
        selected = positions
        headers.append((index, {role: split_unit_header(cells[index, positions[role]])[1] for role in unit_roles.intersection(positions)}))
    if selected is None:
        return None

    header_row = headers[0 if spec.direction == "down" else -1][0]
    data_start_row = header_row + (1 if spec.direction == "down" else -1)
    return (
        Section(sheet.ctx, ResolvedSection(sheet.ws, section_name, header_row)),
        {name: ResolvedColumn(name, selected[name], data_start_row, tuple((index, units.get(name)) for index, units in headers)) for name in names if name in selected},
    )

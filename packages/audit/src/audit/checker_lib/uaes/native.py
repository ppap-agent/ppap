"""UAES source facts over the existing native reader and result contracts.

These helpers read bounded, source-addressed facts. They do not interpret a
customer rule description, generate checks, or choose a customer/engine route.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from documents.files.text_rows import has_word_headers_or_media
from documents.original import snapshot
from documents.read_limits import ReadLimits
from documents.table.address import ref
from documents.table.reader import EvidenceBudget, TableReader

from audit.checker_lib.source_facts import MissingFact, UnknownFact
from audit.evidence import cell_locator
from audit.fact_questions import FactQuestion
from audit.models import Locator, PdfCell
from audit.tools.compare import label_key as key
from audit.tools.read import blank, has_unread_content, located_text


def header(value: Any, aliases: tuple[str, ...]) -> bool:
    actual = key(value)
    for alias in aliases:
        wanted = key(alias)
        if actual == wanted:
            return True
        actual_chinese = "".join(re.findall(r"[\u4e00-\u9fff]", actual))
        wanted_chinese = "".join(re.findall(r"[\u4e00-\u9fff]", wanted))
        if wanted_chinese and not re.search(r"[a-z]", wanted) and actual_chinese == wanted_chinese:
            return True
        if actual.startswith(wanted) and re.fullmatch(r"[a-z0-9/()_.:—-]+", actual[len(wanted) :]):
            return True
        # A bilingual label ("データ数 Number of readings") names the same field as its English words, in any order.
        if re.fullmatch(r"[a-z0-9/()_.:—-]+", wanted) and re.search(r"[^\x00-\x7f]", actual):
            words = re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKC", str(value or "")).casefold())
            wanted_words = re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKC", alias).casefold())
            # Only a multi-word English phrase identifies a field; a lone "CPK" also heads "CPK目标值".
            if len(wanted_words) > 1 and sorted(words) == sorted(wanted_words):
                return True
    return False


class NativeFacts:
    def __init__(self, path: str, version: str, witness):
        self.data = snapshot(path, limits=ReadLimits())
        self.version, self.witness = version, witness
        self.format = self.data["source"]["format"]
        if self.format == ".pdf" and len(self.data["tables"]) > 1 and not self.data.get("coverage", {}).get("unresolved_pages"):
            from audit.pdf_tables import prepare_pdf_workbook

            self.data = prepare_pdf_workbook(path, self.data, ReadLimits())
        self._unread_visual = self.format == ".xls"
        if self.format == ".docx":
            self._unread_visual = has_word_headers_or_media(path)
        self.readers = {table["id"]: TableReader(table, EvidenceBudget()) for table in self.data.get("tables", [])}

    def cell_location(self, table, row, column, fact) -> Locator:
        if self.data.get("prepared_format") == "xlsx":
            source = fact.get("source", {})
            if not all(source.get(field) for field in ("page", "row", "column", "bbox")):
                raise UnknownFact("转换单元格尚无可核对的原 PDF 位置。")
            return PdfCell(page=source["page"], row=source["row"], column=source["column"])
        return cell_locator(self.format, table["id"], row, column)

    def cell(self, table, row, column):
        fact = self.readers[table["id"]].cell(row, column)
        locator = self.cell_location(table, row, column, fact)
        self.witness(locator, fact.get("value"), self.version)
        if fact.get("state") != "known":
            raise UnknownFact("原件单元格含未算出的公式、图像或读取不确定性。")
        return fact.get("value")

    def tables(self):
        return [table for table in self.data.get("tables", []) if not any(word in key(table["id"]) for word in ("填写指南", "填表说明", "填写说明", "评分", "準則", "准则", "数据库"))]

    def columns(self, table, aliases: dict[str, tuple[str, ...]]):
        matches = []
        best = 0
        for row in range(1, min(table["rows"], 60) + 1):
            columns: dict[str, int] = {}
            for column in range(1, min(table["cols"], 120) + 1):
                item = self.readers[table["id"]].cell(row, column)
                if item.get("state") != "known":
                    continue
                for name, names in aliases.items():
                    if header(item.get("value"), names):
                        if name in columns and columns[name] != column:
                            previous = self.readers[table["id"]].cell(row, columns[name])
                            if previous.get("anchor") == item.get("anchor"):
                                continue
                            raise UnknownFact(f"同一表头有重复的{name}列，尚不能确定作用范围。")
                        columns[name] = column
            if len(columns) > best:
                best, matches = len(columns), [(row, columns)]
            elif len(columns) == best and best:
                matches.append((row, columns))
        # Repeated page headers with the same column layout are safe; every
        # physical data row still gets evaluated, never only the first page.
        layouts = {tuple(sorted(columns.items())) for _row, columns in matches}
        if len(layouts) > 1:
            raise UnknownFact("业务表中有多套不同表头，尚不能确定数据范围。")
        if best != len(aliases):
            if has_unread_content(self.data, unread_visual=self._unread_visual):
                raise UnknownFact("所需列未能全部读取，未知区域需核对。")
            missing = sorted(set(aliases) - set(matches[0][1] if matches else ()))
            raise MissingFact("缺少列：" + "、".join(missing))
        start, columns = matches[0]
        for name, column in columns.items():
            self.cell(table, start, column)
        return start, columns

    def field(self, aliases: tuple[str, ...], *, field: str) -> str:
        """Read a unique header value or an explicitly labelled line on the original."""
        values = set()
        candidates = []
        unknown = None
        for table in self.tables():
            reader = self.readers[table["id"]]
            for row in range(1, min(table["rows"], 40) + 1):
                for column in range(1, min(table["cols"], 80) + 1):
                    item = reader.cell(row, column)
                    if item.get("state") != "known" or item.get("anchor") != ref(row, column) or not header(item.get("value"), aliases):
                        continue
                    label = self.cell(table, row, column)
                    merged = next((span for span in table.get("merges", []) if span[0] == row and span[1] == column), None)
                    start = merged[3] + 1 if merged else column + 1
                    if start > table["cols"]:
                        continue
                    col = start
                    if re.search(r"[:：]\s*$", str(label)):
                        while col < min(table["cols"], column + 8) and reader.cell(row, col).get("state") == "known" and blank(reader.cell(row, col).get("value")):
                            col += 1
                        if re.search(r"[:：]\s*$", str(reader.cell(row, col).get("value") or "")):
                            col = start
                    candidates.append(self.cell_location(table, row, col, reader.cell(row, col)))
                    try:
                        value = self.cell(table, row, col)
                    except UnknownFact as exc:
                        unknown = exc
                        continue
                    if not blank(value):
                        values.add(str(value).strip())
        if self.format in {".docx", ".pdf"}:
            for text, locator in located_text(self.data, lambda *args: self.cell_location(*args).model_dump(mode="json")):
                for line in text.splitlines():
                    parts = re.split(r"[:：]", line, maxsplit=1)
                    if len(parts) == 2 and header(parts[0], aliases) and parts[1].strip():
                        self.witness(locator, line, self.version)
                        values.add(parts[1].strip())
        if unknown is not None or not values:
            questions = []
            if len(candidates) == 1:
                questions.append(FactQuestion(file_version_id=self.version, field=field, prompt=f"原件此处“{aliases[0]}”填写的内容是什么？", answer_type="text", locator=candidates[0]))
            raise UnknownFact(str(unknown) if unknown is not None else f"未能唯一读取字段“{aliases[0]}”的对应值。", questions=questions)
        if len(values) > 1:
            raise UnknownFact("身份或字段有多个不同取值，不能任取第一个。")
        return values.pop()

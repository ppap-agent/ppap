"""UAES clause checks on the shared rule engine, reading only UAES's own resource."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from documents.files.text_rows import pdf_page_text, scanned_pages

from audit.checker_lib.excel_agent import ExcelAgent
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.tables import required_section, sheet_extent
from audit.checker_lib.uaes.visual import transcribe_field
from audit.engine.rule_engine import Decision, GuardStop, RuleContext, Sheet
from audit.engine.rule_engine.context import unable
from audit.tools.compare import compact
from audit.tools.read import labelled_values


class UaesExcelAgent(ExcelAgent):
    """A UAES carrier: its sheets, sections and columns come from its EXTRA_RESOURCE only."""

    # The resource module of the document this carrier audits: its DOCUMENT and PDF_SPECS.
    DOCUMENT_MODULE: Any = None
    # Formats this carrier reads. A leaf may hand it another (a DOCX control plan): that original is not read,
    # and every clause is UNABLE.
    SUPPORTED_EXTENSIONS = frozenset({".xlsx", ".xls", ".xlsm", ".pdf"})
    # Whether clauses read the original as tables; a carrier of image or form facts converts nothing.
    TABLES = True

    def _load_workbook(self) -> Any:
        suffix = Path(str(self.audit_file.file_url)).suffix.lower()
        if suffix not in type(self).SUPPORTED_EXTENSIONS:
            raise unable(f"检查程序不能按本条款读取{suffix[1:].upper()}格式的原件，需人工复核。")
        if type(self).TABLES:
            return super()._load_workbook()
        if self._workbook_cache is None:
            from openpyxl import Workbook

            self._workbook_cache = Workbook()
        return self._workbook_cache

    def check(self, ith: int):
        # A need or a cited cell recorded by a clause that stopped early must not reach the next clause.
        self.__dict__.pop("_need", None)
        self.__dict__.pop("_cited", None)
        return super().check(ith)

    def need(self, document: str, *, part: str | None = None, found: str | None = None) -> None:
        """Record the related original this clause lacks (``found``: the other part number it was given instead).
        It is attached to this clause's NG so the report says what to supply; the first need of a clause wins."""
        from audit.contracts import SupplyNeed

        if "_need" not in self.__dict__:
            self.__dict__["_need"] = SupplyNeed(kind="source_mismatch" if found else "missing", document=document, part_number=part or None, found_part_number=found or None)

    def _resolve_resource_doc_type(self):
        # The resources registered for li/nio document types are not UAES's templates.
        return None

    def batch_files(self, kind: str) -> list[Any]:
        """Same-round originals of one UAES type, other than this file."""
        if self.group_context is None:
            return []
        return [item for item in self.group_context.get_files_by_type(kind) if item.audit_id != self.audit_file.audit_id]

    @contextmanager
    def reading(self, ctx: RuleContext, item: Any, document: Any) -> Iterator[RuleContext]:
        """Read one frozen same-round original with this resource; its cells are evidence of its version."""
        from audit.checker_lib.excel import load_workbook_auto

        metadata = getattr(item, "file_metadata", None) or {}
        version = str(metadata.get("file_version_id") or item.audit_id)
        cache = self.__dict__.setdefault("_uaes_related", {})
        if version not in cache:
            source = Path(str(item.file_url))
            expected = metadata.get("source_sha256") or metadata.get("sha256")
            if expected and hashlib.sha256(source.read_bytes()).hexdigest() != expected:
                raise OSError("本轮冻结关联资料已变化，不能完成本项核对。")
            cache[version] = self.convert(str(source), document)[1] if source.suffix.lower() == ".pdf" else load_workbook_auto(str(source))
        with ctx.reading(cache[version], version):
            yield ctx

    def convert(self, path: str, document: Any) -> tuple[Any, Any, Any]:
        """(artifact, workbook, spec): the first of the document's layouts that yields one of its sheets; else the last that converted."""
        from audit.engine.checkers.pdf_evidence import PdfSourceError

        sheets = [sheet.canonical_name for sheet in document.DOCUMENT[0]]
        chosen = None
        for spec in document.PDF_SPECS:
            try:
                chosen = (*self._convert_pdf(path, spec), spec)
            except PdfSourceError:
                continue
            assert self._rule_resource is not None
            probe = RuleContext(None, chosen[1], self._rule_resource)
            if any(probe.find_sheets(name, on_missing=Decision.IGNORE) for name in sheets):
                break
        if chosen is None:
            # No layout found a table: nothing is read as a table; clauses decide on the text layer.
            from openpyxl import Workbook

            self.__dict__.setdefault("_untabled", set()).add(path)
            return None, Workbook(), None
        return chosen

    def untabled(self) -> bool:
        """Whether this PDF original yielded no table under any of its document's layouts."""
        return str(self.audit_file.file_url) in self.__dict__.get("_untabled", set())

    def pdf_mentions(self, *words: str) -> bool:
        """Whether the text layer of this PDF original names any of `words`."""
        if not str(self.audit_file.file_url).lower().endswith(".pdf"):
            return False
        text = compact("".join(pdf_page_text(str(self.audit_file.file_url))))
        return any(compact(word) in text for word in words)

    def _load_pdf_workbook(self, file_url: str) -> Any:
        self._conversion_artifact, self._workbook_cache, self._pdf_spec = self.convert(file_url, type(self).DOCUMENT_MODULE)
        return self._workbook_cache

    def legacy(self) -> Any:
        """The snapshot reader, kept only for facts an image of the original shows (signatures, seals, drawn marks)."""
        if "_legacy" not in self.__dict__:
            from .native import UaesSourceAgent

            self._legacy = UaesSourceAgent(self.audit_file, self.rule, group_context=self.group_context)
            self._legacy._evidence_sources = self.__dict__.setdefault("_observed_sources", [])
        return self._legacy

    def visual(self, fields: dict[str, str], description: str, *, fails_unidentified: bool = False) -> tuple[str, str]:
        """Image facts of the original, each asked as a yes/no question; `fails_unidentified` is the clause's "无法辨识则不通过"."""
        return self._from_legacy(lambda agent: agent.visual_result(fields, description, fails_unidentified=fails_unidentified))

    transcribe = staticmethod(transcribe_field)

    def drawing_title(self, item: Any) -> dict[str, Any]:
        """The title block of a same-round PDF drawing, transcribed once from the bottom right of its first page.

        A drawing's title block is often lettered with vector strokes that never reach the text layer.
        Its transcription is evidence of that drawing's own version.
        """
        version = str((getattr(item, "file_metadata", None) or {}).get("file_version_id") or item.audit_id)
        cache = self.__dict__.setdefault("_drawing_titles", {})
        if version not in cache:
            import fitz
            from documents.pdf.observations import drawing_title_image

            from .resources import drawing_title

            try:
                with fitz.open(str(item.file_url)) as document:
                    page = document[0]
                    image, bbox = drawing_title_image(page)
                title = self.transcribe(image, drawing_title.PROMPT, drawing_title.SCHEMA, f"图纸{Path(str(item.file_url)).name}的标题栏")
                cache[version] = (title, {"kind": "pdf_region", "page": 1, "bbox": bbox, "engine": "ocr_llm", "fact": "drawing_number"})
            except GuardStop as stop:
                cache[version] = stop
        if isinstance(cache[version], GuardStop):
            raise cache[version]
        title, locator = cache[version]
        # Each clause that relies on the title block carries it as its own evidence.
        self.legacy().witness(locator, title.get("drawing_number") or "", version, visual=True)
        return title

    def stamp(self, *, fails_unidentified: bool = False) -> tuple[str, str]:
        """A controlled stamp: the words an EMF picture draws, else an image of the original read by the image model.

        An unreadable stamp fails only for a clause that says "无法辨识则不通过"; otherwise it is left to a person.
        """
        from documents.original import Original

        from audit.checker_lib.uaes.evidence import OriginalReads
        from audit.checker_lib.uaes.visual import controlled_stamp
        from audit.tools.batch import version_of
        from audit.tools.read import retain_source

        doc = Original(version_of(self.audit_file), Path(self.audit_file.file_url))
        reads = OriginalReads(doc)
        result = controlled_stamp(doc, self.audit_file, reads, unreadable_fails=fails_unidentified)
        sources = self.__dict__.setdefault("_observed_sources", [])
        for source in reads.sources:
            retain_source(sources, source)
        if result.status == "ERR":
            raise GuardStop(Decision.ERR, result.reason)
        if result.status == "UNABLE":
            raise unable(result.reason)
        return result.status, result.reason

    def _from_legacy(self, read: Any) -> Any:
        from documents.ai import AIError
        from documents.model_access import ModelUnavailable

        from audit.checker_lib.source_facts import MissingFact, UnknownFact

        try:
            return read(self.legacy())
        except UnknownFact as exc:
            raise unable(str(exc)) from None
        except MissingFact as exc:
            return "NG", str(exc)
        except ModelUnavailable as exc:
            # Only a missing model grant leaves the fact open; a failed or uncertain request is a technical fault.
            if exc.code in ModelUnavailable.UNGRANTED:
                raise unable("当前没有可用的模型，所需原件事实尚未核实。") from None
            raise GuardStop(Decision.ERR, "原件模型请求失败或结果尚未确认，尚未取得业务结论。") from None
        except AIError:
            # A timed-out, refused or malformed model answer is a failed model request, not an unreadable original.
            raise GuardStop(Decision.ERR, "原件模型请求失败或结果尚未确认，尚未取得业务结论。") from None
        except GuardStop:
            raise
        except Exception:
            # Neither a provider's text nor an exception name reaches the finding.
            raise GuardStop(Decision.ERR, "原件读取失败，尚未取得业务结论。") from None

    def cite(self, sheet: Any, row: int, column: int) -> None:
        """Name the cell a clause's basis points at ("第21行起") as its evidence, so the person can open it in the original.

        ``sheet`` is a rule-engine Sheet or a worksheet of this file or of a same-round original. Only cells of an Excel
        original are named: a table read from a PDF has no cell of its own. Naming a cell never changes the verdict."""
        from openpyxl.utils.cell import get_column_letter

        from audit.contracts import EvidenceSource

        ws, ctx = getattr(sheet, "ws", sheet), self._shared_rule_context
        if ctx is None or type(row) is not int or type(column) is not int or row < 1 or column < 1:
            return
        own = str((self.audit_file.file_metadata or {}).get("file_version_id") or self.audit_file.audit_id)
        version = ctx.version_for_worksheet(ws) or (own if getattr(ws, "parent", None) is ctx.workbook else "")
        files = [self.audit_file, *(self.group_context.by_audit_id.values() if self.group_context is not None else ())]
        original = next((item for item in files if str((item.file_metadata or {}).get("file_version_id") or item.audit_id) == version), None)
        if not version or original is None or Path(str(original.file_url)).suffix.lower() not in {".xlsx", ".xls", ".xlsm"}:
            return
        merged = ctx.ops.get_detailed_merge_info(ws, row, column) if ctx.ops is not None else None
        anchor = ws.cell(row=merged.min_row, column=merged.min_col) if merged else ws.cell(row=row, column=column)
        value = getattr(anchor, "value", None)
        payload = {"kind": "xlsx_cell", "sheet": str(ws.title), "cell": f"{get_column_letter(anchor.column)}{anchor.row}", "file_version_id": version}
        source = EvidenceSource(kind="structure", locator=json.dumps(payload, ensure_ascii=False, separators=(",", ":")), excerpt="" if value is None else " ".join(str(value).split())[:500])
        cited = self.__dict__.setdefault("_cited", [])
        # A basis names a handful of places; a long listing keeps its first ones.
        if source not in cited and len(cited) < 20:
            cited.append(source)

    def named(self, place: str) -> str:
        """A place for a basis; the cell it remembers becomes this clause's evidence."""
        if isinstance(place, Place) and place.cell is not None:
            self.cite(*place.cell)
        return str(place)

    def _finalize_audit_result(self, result: Any, *, rule_no: int, phase: Any, ctx: RuleContext | None = None) -> Any:
        result = super()._finalize_audit_result(result, rule_no=rule_no, phase=phase, ctx=ctx)
        need = self.__dict__.pop("_need", None)
        if need is not None and result.status == "NG" and result.supply is None:
            result = result.model_copy(update={"supply": need})
        cited = tuple(self.__dict__.pop("_cited", ()))
        if cited:
            from audit.contracts import AuditEvidence

            suffix: Any = Path(str(self.audit_file.file_url)).suffix.lower().lstrip(".")
            current = result.evidence or AuditEvidence(required="structure", used="none", source_format=suffix, prepared_format=suffix, sources=())
            # The cells the basis names are the clause's evidence; the full list of cells read stays out, a visual source stays.
            sources = (*cited, *(source for source in current.sources if source.kind != "structure" and source not in cited))
            used = "both" if len({source.kind for source in sources}) > 1 else sources[0].kind
            result = result.model_copy(update={"evidence": current.model_copy(update={"sources": sources, "used": used})})
        observed = self.__dict__.get("_observed_sources")
        if not observed:
            return result
        sources = tuple(observed)
        observed.clear()
        from audit.checker_lib.uaes.evidence import original_evidence

        extension = Path(str(self.audit_file.file_url)).suffix.lower().lstrip(".")
        evidence = result.evidence or original_evidence(extension, ())
        merged = (*evidence.sources, *(source for source in sources if source not in evidence.sources))
        used = "both" if len({source.kind for source in merged}) > 1 else merged[0].kind
        # Each fact this clause read from the original image is a check made, as a Fluent read is.
        performed = (result.checks_performed or 0) + len(sources)
        return result.model_copy(update={"evidence": evidence.model_copy(update={"sources": merged, "used": used}), "checks_performed": performed})

    section = staticmethod(required_section)

    def drawn(self, sheet: Sheet, row: int, column: int) -> bool | None:
        """Whether a cell converted from this PDF original holds an image or a stroke on its page; None when it cannot be placed.

        A blank converted cell is not blank on the page when a graphic fills it; a PDF converts text only.
        """
        path = str(self.audit_file.file_url)
        if not path.lower().endswith(".pdf") or sheet.ws.parent is not self._workbook_cache:
            return False
        spec = self.__dict__.get("_pdf_spec")
        if spec is None:
            return None
        from documents.pdf.observations import graphic_inside, workbook_cell_sources

        if "_cell_sources" not in self.__dict__:
            self._cell_sources, self._cell_tolerance = workbook_cell_sources(path, spec, self._workbook_cache)
        merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row, column)
        anchor = (merged.min_row, merged.min_col) if merged else (row, column)
        found = self._cell_sources.get((self._workbook_cache.sheetnames.index(sheet.title), *anchor))
        if found is None:
            return None
        page, bbox = found
        return graphic_inside(path, page, bbox, self._cell_tolerance)

    def uncomputed(self, sheet: Sheet, row: int, column: int) -> bool:
        """A formula whose result the original does not store reads blank, yet its value is unknown."""
        path = str(self.audit_file.file_url)
        if not path.lower().endswith((".xlsx", ".xlsm")) or sheet.ws.parent is not self._workbook_cache:
            return False
        if "_formulas" not in self.__dict__:
            from audit.checker_lib.excel import load_workbook

            self._formulas = load_workbook(path, formulas=True)
        value = self._formulas[sheet.title].cell(row, column).value
        return isinstance(value, str) and value.startswith("=")

    def unread_pages(self) -> list[int]:
        return scanned_pages(str(self.audit_file.file_url))

    @staticmethod
    def labelled(sheet: Sheet, aliases: tuple[str, ...]) -> list[str]:
        rows, columns = sheet_extent(sheet)
        return labelled_values(sheet, aliases, rows=rows, columns=columns)

"""PSW object scope and quantifiers over established, source-located facts."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

import fitz
from documents.files.printed import PrintedPage

from audit.contracts import AuditInput
from audit.models import EvidenceSource, Locator, PdfPage
from audit.proofs import ClauseProof, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated, proof_all
from audit.tools.audit_ir import Read, Unread
from audit.tools.visual import OpticalReads, VisualFactsUnavailable

from .ocr_visual_facts import observe_ocr_scopes
from .psw_checkbox_evidence import OPTION_MARK_FIELDS
from .psw_pdf_evidence import located_pdf_observations
from .psw_visual_evidence import (
    PSW_RULE_FIELDS,
    SIGNATURE_IMAGE_DESCRIPTION,
    PswPolicy,
    prove_psw_authorization,
    prove_psw_company_stamp,
    prove_psw_observation,
    psw_authorization_gate,
    psw_disposition,
)

REFERENCE = "psw_reference_content"
_REFERENCE_DESCRIPTION = (
    "页面用途：true表示仅用作样例、模板展示或填写指导，false表示本次实际提交的业务表，不是问是否存在业务字段。"
    "依据用途标记和整页构成判断，不要求出现EXAMPLE字样；例如背景表样上叠加多处讲解批注，是填写指导的正向证据。"
    "不能因缺少签字、印章、零件号或其他必填值而认定样例，也不能将空白字段的false用于此用途字段。"
    "真实提交即使未填写完整也为false；真实业务与说明混排时不能将整页排除。用途无法确认返回null。"
)
_REFERENCE_HEADING = re.compile(r"^(?:EXAMPLE|SAMPLE|样例|示例|样张|填写说明|填表说明)(?:\s*[:：].*)?$", re.IGNORECASE)
_GUIDANCE = re.compile(r"填写说明|填表说明|填写为|必须手签|样例页|示例页|\b(?:EXAMPLE|SAMPLE)\b", re.IGNORECASE)
_DISPOSITION = frozenset({"disposition_visible", "approved_checked", "conditional_checked", "rejected_checked"})
_STAMP = frozenset({"psw_stamp_present", "psw_stamp_ends_with_company"})


def _reference_role(text: str) -> bool | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and _REFERENCE_HEADING.fullmatch(lines[0]):
        return True
    return None if _GUIDANCE.search(text) else False


def _scope_gap(point_id: str, label: str, sources: tuple[EvidenceSource, ...] = ()) -> ClauseProof:
    return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=label, sources=sources)),))


def _missing_form(point_id: str, label: str, rule_text: str, sources: tuple[EvidenceSource, ...]) -> ClauseProof:
    if not sources:
        return _scope_gap(point_id, "缺少覆盖所查页面的原件依据。")
    scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
    defect = ScopeDefect(point_id=point_id, requirement=label, observation="所查页面中没有实际提交的对应表单。", rule_quote=rule_text, scope=scope, sources=sources)
    return ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)


class _Objects:
    """One execution-local projection; original files and business rules stay fixed."""

    def __init__(self, audit: AuditInput, digest: str, cache: dict, policy: PswPolicy, optical: OpticalReads | None = None):
        self.policy = policy
        from documents.pdf.observations import valid_pdf_bbox

        from audit.engine.checkers.pdf_field_region import pdf_field_region
        from audit.engine.checkers.psw_checkbox_evidence import read_disposition_facts
        from audit.engine.checkers.visual_facts import _native_disposition_texts, _region_may_hold_stamp

        self.audit, self.digest, self.cache = audit, digest, cache
        self.warrants: list[int] = []
        self.form_pages: set[int] = set()
        self.disposition_forms: set[int] = set()
        self.authorization_pages: list[int] = []
        self.authorization_ambiguous: set[int] = set()
        self.roles: dict[int, bool | None] = {}
        self.facts: dict[int, dict[str, object]] = {}
        self.optical = optical or OpticalReads(audit.audit_id, None)
        self.known: dict[tuple[int, str], Read[Any] | Unread | Exception] = cache.setdefault(("psw_fields", audit.audit_id, policy), {})
        self.page_bounds: dict[int, fitz.Rect] = {}
        self.sources: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.anchors: dict[tuple[int, str], list[tuple[dict, EvidenceSource]]] = {}
        self.bound_count = 0
        self.ambiguous: set[int] = set()
        self.unresolved_pages: set[int] = set()
        with fitz.open(audit.file_url) as document:
            if document.needs_pass:
                raise VisualFactsUnavailable("原件访问权限尚不能确认。")
            self.pages = list(range(1, len(document) + 1))
            for number in self.pages:
                page = document[number - 1]
                page.set_rotation(0)
                self.page_bounds[number] = page.rect
                view = PrintedPage(page)
                text = view.text()
                self.roles[number] = _reference_role(text)
                self.facts[number] = {}
                signatures, dispositions = view.search("经授权的供方代表签字"), view.search("认可情况")
                if signatures or dispositions:
                    self.warrants.append(number)
                    if view.search("零件提交保证书") or view.search("Part Submission Warrant"):
                        if signatures and dispositions:
                            self.form_pages.add(number)
                        if dispositions:
                            self.disposition_forms.add(number)
                    if len(signatures) > 1 or len(dispositions) > 1:
                        self.ambiguous.add(number)

                    def note_option(raw, excerpt, *, visual):
                        self._note(raw, excerpt, visual=visual)
                        self.facts[number][raw["fact"]] = raw["observed_value"]

                    read_disposition_facts(
                        [item for item in _native_disposition_texts(page) if valid_pdf_bbox(item["pdf_bbox"], page.rect.width, page.rect.height)],
                        note_option,
                        page=number,
                        source_sha256=digest,
                        filled_disposition=policy.filled_disposition,
                        submission=True,
                    )
                authorizations = view.search("部门章授权声明")
                if authorizations:
                    self.authorization_pages.append(number)
                    if len(authorizations) > 1:
                        self.authorization_ambiguous.add(number)
                    elif len(view.search("公司名称")) == 1:
                        region = pdf_field_region(page, {"authorization_company_stamp_present"}, view=view)
                        if region != page.rect and valid_pdf_bbox(list(region), page.rect.width, page.rect.height) and not _region_may_hold_stamp(page, region):
                            self.facts[number]["authorization_company_stamp_present"] = False
                            self._note(
                                {
                                    "kind": "pdf_region",
                                    "page": number,
                                    "bbox": list(region),
                                    "coordinate_system": "pdf_points_unrotated",
                                    "element": "authorization_stamp_region",
                                    "fact": "authorization_company_stamp_present",
                                    "observed_value": False,
                                },
                                "完整公司章区域未包含图形印章对象",
                                visual=False,
                            )
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                compact = re.sub(r"\s+", "", text)
                checklist = bool(lines and lines[0] == "生产件批准交付物文件清单" and all(label in compact for label in ("序号", "项目", "确认方法", "交付形式", "附件")))
                non_submission = bool(lines and lines[0] == "PPAP文件无法提交声明" and all(label in compact for label in ("序号", "文件类型", "无法提交", "现场查阅审核")))
                if (checklist or non_submission) and not signatures and not dispositions and not authorizations and (heading := view.search(lines[0])):
                    self._note(
                        {
                            "kind": "pdf_region",
                            "page": number,
                            "bbox": list(heading[0]),
                            "coordinate_system": "pdf_points_unrotated",
                            "coverage": "native_document_heading",
                        },
                        lines[0],
                        visual=False,
                    )
                elif not signatures and not dispositions and not authorizations and self.roles[number] is not True and _region_may_hold_stamp(page, page.rect):
                    # An unclassified visual page may contain another warrant
                    # or authorization. Do not add scanning or exclude it.
                    self.unresolved_pages.add(number)
                    self.ambiguous.add(number)
                    self.roles[number] = None
                    self.facts[number][REFERENCE] = None
                    self._note(
                        {
                            "kind": "pdf_region",
                            "page": number,
                            "bbox": list(page.rect),
                            "file_version_id": audit.audit_id,
                            "coordinate_system": "pdf_points_unrotated",
                            "fact": REFERENCE,
                            "observed_value": None,
                            "coverage": "unreadable",
                        },
                        "此页有未分类图形内容，不能排除额外保证书或授权声明。",
                        visual=False,
                    )
                if self.roles[number] is True:
                    self._note(
                        {
                            "kind": "pdf_region",
                            "page": number,
                            "bbox": list(page.rect),
                            "file_version_id": audit.audit_id,
                            "coordinate_system": "pdf_points_unrotated",
                            "fact": REFERENCE,
                            "observed_value": True,
                        },
                        lines[0],
                        visual=False,
                    )
            if not self.warrants and len(document) == 1:
                self.warrants = [1]

    def _note(self, locator, excerpt, **kwargs):
        self.sources.append((({"file_version_id": self.audit.audit_id, "source_sha256": self.digest, **locator}, excerpt), kwargs))

    def read(self, pages: list[int], fields: dict[str, str]) -> None:
        selected: dict[str, list[str]] = {}
        for number in pages:
            if self.roles[number] is True:
                continue
            if number not in self.ambiguous:
                for field in fields:
                    if field not in self.facts[number] and not (field.startswith("authorization_") and number in self.authorization_ambiguous):
                        selected.setdefault(field, []).append(f"pdf:{number}")
            if self.roles[number] is None and REFERENCE not in self.facts[number]:
                selected.setdefault(REFERENCE, []).append(f"pdf:{number}")
        if not selected:
            return
        requests = [(int(scope.split(":")[1]), field) for field, scopes in selected.items() for scope in scopes]
        if self.optical.supplied is None:
            pending: dict[str, list[str]] = {}
            for page, field in requests:
                known = self.known.get((page, field))
                if isinstance(known, Exception):
                    raise known
                if known is None:
                    pending.setdefault(field, []).append(f"pdf:{page}")
            if pending:
                self.observe(pending, fields)
        for page, field in requests:
            known = self.known.get((page, field))
            item = self.optical.bind(field, self.on_page(page), known if isinstance(known, (Read, Unread)) else None)
            value = item.raw if isinstance(item, Read) else None
            self.facts[page][field] = value
            if item.source is not None:
                self.anchors[page, field] = [({"observed_value": value}, item.source)]
            if field == REFERENCE:
                self.roles[page] = value

    def on_page(self, page: int):
        def accepts(loc: Locator) -> bool:
            if not isinstance(loc, PdfPage) or loc.page != page or not loc.region or None in loc.region:
                return False
            rect = fitz.Rect(loc.region)
            return not rect.is_empty and self.page_bounds[page].contains(rect)

        return accepts

    def observe(self, selected: dict[str, list[str]], fields: dict[str, str]) -> None:
        from audit.engine.checkers.visual_facts import _pdf_images

        needed = {field: _REFERENCE_DESCRIPTION if field == REFERENCE else fields[field] for field in selected}
        numbers = sorted({int(scope.split(":")[1]) for scopes in selected.values() for scope in scopes})
        if len(numbers) > 10:
            raise VisualFactsUnavailable("本次所需原页超出有界视觉读取范围。")
        regions = {field.removesuffix("_mark") if field in OPTION_MARK_FIELDS else field: text for field, text in needed.items()}
        images, context = _pdf_images(self.audit, numbers, self.digest, regions)
        sources = []
        try:
            observed = observe_ocr_scopes(
                images, needed, lambda raw, excerpt, *, visual=False: sources.append((raw, excerpt, visual)), field_scopes=selected, context_by_scope=context, request_cache=self.cache
            )
        except Exception as exc:
            for field, scopes in selected.items():
                for scope in scopes:
                    self.known[int(scope.split(":")[1]), field] = exc
            raise
        located = located_pdf_observations(self.audit, self.digest, sources)
        for field, scopes in selected.items():
            for scope in scopes:
                page = int(scope.split(":")[1])
                value = observed.get(scope, {}).get(field)
                anchors = [(raw, source) for raw, source in located if raw["page"] == page and raw.get("fact") == field]
                self.known[page, field] = self.located(page, value, anchors)

    def bind_sources(self) -> None:
        new = self.sources[self.bound_count :]
        if not new:
            return
        observations = [(args[0], args[1], kw.get("visual", False)) for args, kw in new]
        for raw, source in located_pdf_observations(self.audit, self.digest, observations):
            key = raw["page"], raw.get("fact", "")
            self.anchors.setdefault(key, []).append((raw, source))
        self.bound_count = len(self.sources)

    def observed(self, page: int, field: str) -> Read[Any] | Unread:
        value = self.facts[page].get(field)
        anchors = self.anchors.get((page, field), ())
        return self.located(page, value, anchors)

    @staticmethod
    def located(page: int, value: object, anchors) -> Read[Any] | Unread:
        for raw, source in anchors:
            if value is not None and raw.get("observed_value") == value:
                return Read(value, source)
        sources = {(source.file_version_id, source.locator) for _, source in anchors}
        site = anchors[0][1] if len(sources) == 1 and all(raw.get("coverage") != "conflicting" for raw, _ in anchors) else None
        return Unread(f"第{page}页的该项原件事实未能确认。", site)

    def needs_mark(self, field: str) -> bool:
        return f"{field}_mark" in OPTION_MARK_FIELDS and not (field in _DISPOSITION and self.policy.filled_disposition)

    def confirm_marks(self, pages: list[int], fields: dict[str, str]) -> None:
        for page in pages:
            needed = {}
            for field, description in fields.items():
                observed = self.observed(page, field)
                if self.needs_mark(field) and isinstance(observed, Read) and observed.raw is True and observed.source.kind == "visual":
                    needed[f"{field}_mark"] = (
                        f"只观察{description}所指的选项。实际复选框可确定处于选中状态（如框内有勾或叉），或文字附有☑☒✓✔√时填checked；仅印有实心方块■时填square；清晰未选填empty；无法辨别或无法对应此项时填null。"
                    )
            if needed:
                self.read([page], needed)

    def field(self, page: int, field: str) -> Read[Any] | Unread:
        observed = self.observed(page, field)
        if not self.needs_mark(field) or not isinstance(observed, Read) or observed.raw is not True or observed.source.kind != "visual":
            return observed
        mark = self.observed(page, f"{field}_mark")
        if isinstance(mark, Read) and mark.raw in ("checked", "square"):
            return Read(mark.raw == "checked", mark.source)
        return Unread("未能核实此项使用了条文认可的勾选标记。", mark.source or observed.source)

    def scope_sources(self, pages: list[int]) -> tuple[EvidenceSource, ...]:
        return tuple(dict.fromkeys(source for (page, field), entries in self.anchors.items() if page in pages and field in {"", REFERENCE} for _, source in entries))

    def fields(self, pages: list[int]) -> dict[str, Read[Any] | Unread]:
        """Repeated pages can describe one form. They must agree before an observed field can be used."""
        result: dict[str, Read[Any] | Unread] = {}
        for name in {key for page in pages for key in self.facts[page]}:
            items = [self.field(page, name) for page in pages]
            first = items[0]
            if len(items) == 1 or isinstance(first, Read) and all(isinstance(item, Read) and item.raw == first.raw for item in items):
                result[name] = first
            else:
                result[name] = Unread("同一表单各页对该字段的读取不一致。")
        return result

    def authorization(self, pages: list[int], rule_text: str) -> ClauseProof:
        candidates = [page for page in pages if self.roles[page] is not True]
        tables = {page: self.field(page, "authorization_table_present") for page in candidates}
        possible = [page for page, fact in tables.items() if isinstance(fact, Unread) or fact.raw is True]
        present = [fact.source for page, fact in tables.items() if self.roles[page] is False and isinstance(fact, Read) and fact.raw is True]
        if len(present) > 1 or self.authorization_ambiguous.intersection(possible):
            return _scope_gap("authorization-scope", "有多个候选授权声明，需人工确认。", tuple(present))
        if self.unresolved_pages or len(possible) > 1 or any(self.roles[page] is None for page in possible):
            return _scope_gap("authorization-scope", "授权声明的范围尚未查清。", self.scope_sources(pages))
        if possible:
            page = possible[0]
            return prove_psw_authorization(self.fields([page]), rule_text=rule_text, point_id=f"authorization-{page}")
        absent = tuple(fact.source for fact in tables.values() if isinstance(fact, Read) and fact.raw is False)
        return _missing_form("authorization", "应有实际提交的盖章授权声明。", rule_text, tuple(dict.fromkeys((*absent, *self.scope_sources(pages)))))

    def forms(self, rule_no: int) -> list[list[int]]:
        pages = [page for page in self.warrants if self.roles[page] is not True]
        independent = self.disposition_forms if rule_no in {8, 9, 10} else self.form_pages
        return [pages] if len(pages) > 1 and not independent.issuperset(pages) else [[page] for page in pages]

    def aggregate(self, rule_no: int, rule_text: str, authorization: ClauseProof | None = None, *, today: date | None = None) -> ClauseProof:
        business = []
        unknown = bool(self.unresolved_pages)
        authorization_required = False
        for pages in self.forms(rule_no):
            if any(page in self.ambiguous for page in pages):
                unknown = True
                continue
            facts = self.fields(pages)
            point_id = f"psw-{rule_no}-p{pages[0]}"
            is_business = all(self.roles[page] is False for page in pages)
            if rule_no == 3 and authorization is not None and is_business:
                stamp = prove_psw_company_stamp(facts, rule_text=rule_text, point_id=point_id)
                if stamp.status == "NG":
                    business.append(psw_authorization_gate(stamp))
                    authorization_required = True
                    continue
            proof = prove_psw_observation(rule_no, facts, rule_text=rule_text, point_id=point_id, date_policy=self.policy.date, authorization=authorization, today=today)
            if is_business:
                business.append(proof)
            else:
                unknown |= proof.status != "PASS" or len(pages) > 1
        if unknown or not business and not all(role is True for role in self.roles.values()):
            business.append(_scope_gap("warrant-scope", "业务保证书的范围尚未查清，需核对表单用途与边界。", self.scope_sources(self.pages)))
        if not business:
            return _missing_form("warrant", "应有本次实际提交的保证书。", rule_text, self.scope_sources(self.pages))
        if authorization_required and authorization is not None:
            business.append(authorization)
        return proof_all(*business)

    def evaluate(self, rule_no: int, rule_text: str, *, today: date | None = None) -> ClauseProof:
        required = PSW_RULE_FIELDS[rule_no]
        if _STAMP.intersection(required):
            first = {field: description for field, description in required.items() if field in _STAMP}
        elif _DISPOSITION.intersection(required):
            first = {field: PSW_RULE_FIELDS[8][field] for field in PSW_RULE_FIELDS[8] if field in _DISPOSITION}
        else:
            first = {field: text for field, text in required.items() if not field.startswith("authorization_")}
        self.read(self.warrants, first)
        self.bind_sources()
        if rule_no in {8, 9, 10}:
            self.confirm_marks(self.warrants, first)
        forms = [pages for pages in self.forms(rule_no) if not self.ambiguous.intersection(pages)]
        authorization = None
        stamps = [prove_psw_company_stamp(self.fields(pages), rule_text=rule_text, point_id="stamp") for pages in forms] if rule_no == 3 else []
        if any(proof.status == "NG" or proof.fact_questions for proof in stamps):
            pages = self.authorization_pages or self.pages
            authorization = self.authorization(pages, rule_text)
            if authorization.status == "UNABLE":
                self.read(pages, {field: text for field, text in required.items() if field.startswith("authorization_")})
                self.bind_sources()
                authorization = self.authorization(pages, rule_text)
        elif rule_no == 5:
            # A missing stamp already proves this form fails. An unexamined signature remains an explicit gap.
            pages_to_read = [page for pages in forms if prove_psw_observation(rule_no, self.fields(pages), rule_text=rule_text, point_id="signature").status != "NG" for page in pages]
            if not self.policy.typed_signature:
                from .pdf_field_region import empty_signature_image_region

                with fitz.open(self.audit.file_url) as document:
                    for number in pages_to_read:
                        page = document[number - 1]
                        page.set_rotation(0)
                        region = empty_signature_image_region(page)
                        if region is not None:
                            self.facts[number]["authorized_signature_present"] = False
                            self._note(
                                {
                                    "kind": "pdf_region",
                                    "page": number,
                                    "bbox": list(region),
                                    "coordinate_system": "pdf_points_unrotated",
                                    "fact": "authorized_signature_present",
                                    "observed_value": False,
                                },
                                "签字栏内没有签名图片或手写图形。",
                                visual=False,
                            )
            description = SIGNATURE_IMAGE_DESCRIPTION if not self.policy.typed_signature else required["authorized_signature_present"]
            self.read(pages_to_read, {"authorized_signature_present": description})
        elif rule_no in {8, 9, 10}:
            branch = "approved_checked" if rule_no == 8 else "conditional_checked"
            selected_pages = [page for pages in forms if psw_disposition(self.fields(pages), rule_text=rule_text, point_id="disposition")[1] == branch for page in pages]
            remaining = {field: text for field, text in required.items() if field not in first}
            if rule_no in {9, 10}:
                # Date and comments share the conditional-approval read. Each clause uses only its own field.
                comment_slot = "右侧或紧邻下方" if self.policy.comment_below else "右侧"
                remaining = {
                    "approval_date": PSW_RULE_FIELDS[9]["approval_date"],
                    "comments_present": f"只观察“补充评论”字段{comment_slot}的填写区。有文字（含/）为true，所需填写区均明确空白为false；其他栏的标题或文字不算，无法定位填写区为null。",
                }
            self.read(selected_pages, remaining)
            if rule_no == 8:
                self.confirm_marks(selected_pages, remaining)
        self.bind_sources()
        return self.aggregate(rule_no, rule_text, authorization, today=today)


def prove_psw_pdf_rule(audit: AuditInput, rule_no: int, *, rule_text: str, cache: dict, policy: PswPolicy, today: date | None = None, optical: OpticalReads | None = None) -> ClauseProof:
    """Evaluate all PDF objects through one source-located scope boundary."""
    from audit.engine.checkers.visual_facts import _source_identity

    path = Path(audit.file_url)
    if path.suffix.lower() != ".pdf" or not path.is_file():
        raise VisualFactsUnavailable("未取得本轮 PDF 原件。")
    digest = _source_identity(audit, cache)
    objects = _Objects(audit, digest, cache, policy, optical)
    if objects.optical.supplied is not None:
        return objects.evaluate(rule_no, rule_text, today=today)
    from documents.ocr.env import ocr_policy_identity

    identity = ("ocr_policy", audit.audit_id)
    ocr_policy = ocr_policy_identity()
    if identity in cache and cache[identity] != ocr_policy:
        raise ValueError("OCR configuration changed during the audit")
    cache[identity] = ocr_policy
    return objects.evaluate(rule_no, rule_text, today=today)

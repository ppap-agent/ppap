"""Read named visual facts from a frozen original, retaining the source locations."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeAlias, TypeVar, overload

from documents.original import Original

from audit.clause_execution import active_clause
from audit.clauses import read_failure
from audit.contracts import AuditInput, EvidenceSource
from audit.engine.rule_engine.context import ReadAbort
from audit.engine.rule_engine.context import unable as unread_field
from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.models import ExcelRange, FileSpan, Locator, ModelObservation, PdfPage, public_locator
from audit.proofs import ClauseProof, ImageReading, OpticalField, ReadFailure, ReadScope, ScopeDefect, Undetermined, UnreadGap
from audit.tools.audit_ir import Read, Unread
from audit.tools.read import evidence_source

Presence: TypeAlias = Literal["present", "absent", "unreadable", "unknown"]


def boolean_visual_proof(
    *,
    point_id: str,
    scope_label: str,
    reason: str,
    requirement: str,
    absent_observation: str,
    rule_quote: str,
    sources: tuple[EvidenceSource, ...],
    prompt: str | None = None,
    question_source: EvidenceSource | None = None,
) -> ClauseProof:
    """Freeze a binary question only when its answer belongs to one original location."""
    gap = Undetermined(gap=UnreadGap(point_id=point_id, scope_label=scope_label, reason=reason, sources=sources))
    site = question_source
    if site is None and len({(source.file_version_id, source.locator) for source in sources}) == 1:
        site = sources[0]
    if site is None or isinstance(site.locator, FileSpan) or public_locator(site.locator) is None or not rule_quote.strip():
        return ClauseProof(outcomes=(gap,))
    # The answer establishes visual content. The frozen source only locates it.
    visual_site = EvidenceSource(file_version_id=site.file_version_id, kind="visual", locator=site.locator)
    when_false = ScopeDefect(point_id=point_id, requirement=requirement, observation=absent_observation, rule_quote=rule_quote, scope=ReadScope(total=1, checked=1), sources=(visual_site,))
    question = FactQuestion(file_version_id=site.file_version_id, field=point_id, prompt=prompt or f"原件此处的{requirement}吗？", answer_type="boolean", locator=site.locator, when_false=when_false)
    evaluation = BooleanFactEvaluation(file_version_id=site.file_version_id, facts={point_id: None}, when_false={point_id: when_false}, resolves_point=point_id, description=requirement)
    return ClauseProof(outcomes=(gap,), fact_questions=(question,), fact_evaluation=evaluation)


# The document object belongs to one frozen target in one run. Only immutable
# pixels are reusable; facts, diagnostics, model calls and witnesses remain local.
_render_source: ContextVar[Original | None] = ContextVar("clause_render_source", default=None)


@contextmanager
def rendering_original(doc: Original):
    token = _render_source.set(doc)
    try:
        yield
    finally:
        _render_source.reset(token)


def original_region_pixels(path: Path, key: tuple, render: Callable[[], tuple[bytes, int, int]]) -> tuple[bytes, int, int]:
    source = _render_source.get()
    if source is None or source.path != path:
        return render()
    cache = source.rendered_regions
    if key in cache:
        pixels = cache.pop(key)
        cache[key] = pixels
        return pixels
    pixels = render()
    # At most 12 immutable views of at most 4 MiB each, capped at 16 MiB total per target.
    if len(pixels[0]) <= 4 * 1024 * 1024:
        total = sum(len(entry[0]) for entry in cache.values())
        while cache and (len(cache) >= 12 or total + len(pixels[0]) > 16 * 1024 * 1024):
            oldest = next(iter(cache))
            total -= len(cache.pop(oldest)[0])
        cache[key] = pixels
    return pixels


def is_present(state: Presence, *, unreadable: Literal[False] | None) -> bool | None:
    """Translate a presence observation into a predicate using the clause's illegibility policy."""
    if state == "present":
        return True
    if state == "absent":
        return False
    return unreadable if state == "unreadable" else None


class VisualFactsUnavailable(ValueError):
    """The original or the selected runtime cannot supply the requested visual facts."""


_Reading = TypeVar("_Reading", bound=ModelObservation)
_logger = logging.getLogger(__name__)


def normalize_observation(schema: type[_Reading], raw: object) -> _Reading:
    """Adapt only fresh OCR output. Frozen readings and the final facts keep their strict types."""
    from pydantic import ValidationError

    try:
        return schema.model_validate(raw)
    except ValidationError as error:
        if not isinstance(raw, dict):
            raise
        # Deal only with fields the declared type rejected. Never remove a declared note,
        # coerce a string/boolean, or round a coordinate to make an observation fit.
        clean = raw.copy()
        for issue in error.errors(include_context=False, include_url=False, include_input=False):
            match issue["type"], issue["loc"]:
                case "extra_forbidden", (str(key),) if key not in schema.model_fields:
                    # Models can echo the closed-object schema flag as a member of the answer.
                    flag = key == "additionalProperties" and raw.get(key) is False
                    annotation = key in {"notes", "note", "comment", "explanation"} and isinstance(raw.get(key), str)
                    if not (flag or annotation):
                        raise
                    clean.pop(key)
                case "int_type", (str(key), int(index)) if isinstance(raw.get(key), list) and 0 <= index < len(raw[key]):
                    value = raw[key][index]
                    if not isinstance(value, float) or not value.is_integer() or abs(value) >= 2**53:
                        raise
                    if clean[key] is raw[key]:
                        clean[key] = raw[key].copy()
                    clean[key][index] = int(value)
                case _:
                    raise
        observed = schema.model_validate(clean)
        _logger.info("ocr_observation_normalized")
        return observed


def visual_frame(locator: Locator, *, version: str | None = None) -> EvidenceSource:
    run = active_clause.get()
    return EvidenceSource(file_version_id=version or (run.target if run else "original"), kind="visual", locator=locator)


def _request_image(images: list[bytes], prompt: str, response_schema: dict) -> dict:
    from audit.engine.checkers.ocr_visual_facts import request_ocr_visual_facts
    from audit.engine.runtime import get_runtime

    runtime = get_runtime()
    request = getattr(runtime, "read_ocr_visual_facts", None) if runtime is not None else request_ocr_visual_facts
    if not callable(request):
        raise VisualFactsUnavailable("当前运行环境不能读取原件图像。")
    return request(images=images, prompt=prompt, response_schema=response_schema)


@dataclass(frozen=True)
class SupplementalView:
    """Plan-selected regions. The host reselects them without rendering or calling the model."""

    render: Callable[[], list[bytes]]


@overload
def transcribe(
    images: list[bytes] | SupplementalView, prompt: str, schema: type[_Reading], *, name: str = "transcription", frames: tuple[EvidenceSource, ...], output_correction: str | None = None
) -> _Reading: ...


@overload
def transcribe(images: list[bytes], prompt: str, schema: dict, *, name: str = "transcription", frames: tuple[EvidenceSource, ...], output_correction: str | None = None) -> dict: ...


def transcribe(
    images: list[bytes] | SupplementalView,
    prompt: str,
    schema: dict | type[_Reading],
    *,
    name: str = "transcription",
    frames: tuple[EvidenceSource, ...],
    output_correction: str | None = None,
) -> dict | _Reading:
    """Transcribe the supplied original images. Only an invalid answer can trigger a supplied correction."""
    from documents.ai import AIError

    if not frames or any(frame.kind != "visual" for frame in frames) or (not isinstance(images, SupplementalView) and len(frames) != len(images)):
        raise VisualFactsUnavailable("每幅图像都须绑定原件位置。")
    run = active_clause.get()
    operation = name if isinstance(schema, dict) else schema.__name__
    frozen = run is not None and run.supplied is not None and not (run.inspect_gaps and len(run.image_readings) >= len(run.supplied.image_readings) and isinstance(images, SupplementalView))
    if frozen:
        assert run is not None and run.supplied is not None
        index = len(run.image_readings)
        if index >= len(run.supplied.image_readings):
            raise VisualFactsUnavailable("该原件范围没有已核实的转写。")
        reading = run.supplied.image_readings[index]
        if reading.operation != operation or reading.frames != frames:
            raise VisualFactsUnavailable("图像范围或转写角色与本次请求不符。")
        # A supplied answer is immutable. Only a fresh view can be requested again.
        output_correction = None

        def response(instructions: str):
            return reading.facts
    else:
        if isinstance(images, SupplementalView):
            if not run or not run.inspect_gaps:
                raise VisualFactsUnavailable("当前读取不允许增补观察。")
            inputs = images.render()
            if len(inputs) != len(frames) or not all(inputs):
                raise VisualFactsUnavailable("补读范围未取得完整图像。")
        else:
            inputs = images

        def response(instructions: str):
            import copy
            import hashlib
            import json

            from documents.model_access import ModelUnavailable, current_model_access

            from audit.engine.runtime import get_runtime

            rt = get_runtime()
            cache_fn = getattr(rt, "cache_image_observation", None)
            if callable(cache_fn):
                try:
                    model_id = json.dumps(current_model_access("vision").identity(), sort_keys=True)
                except ModelUnavailable:
                    model_id = ""
                img_hashes = tuple(hashlib.sha256(img).hexdigest() for img in inputs)
                key = ("image_obs", model_id, img_hashes, instructions, json.dumps(response_schema, sort_keys=True, ensure_ascii=False))
                return copy.deepcopy(cache_fn(key, lambda: copy.deepcopy(_request_image(inputs, instructions, response_schema))))
            return _request_image(inputs, instructions, response_schema)

    from jsonschema import Draft202012Validator
    from pydantic import ValidationError

    # Variable field inventories have a runtime schema. Fixed operations use the declared output type.
    response_schema = {"name": name, "schema": schema if isinstance(schema, dict) else schema.model_json_schema()}

    def observe_image(instructions: str) -> dict | _Reading:
        nonlocal output_correction
        raw = response(instructions)
        result: dict | _Reading
        if not isinstance(schema, dict):
            try:
                result = schema.model_validate(raw) if frozen else normalize_observation(schema, raw)
            except ValidationError as error:
                if not frozen and output_correction is None and any(item["type"] == "missing" for item in error.errors(include_input=False)):
                    output_correction = "回看同一原图，按给定结构返回所有必填字段。只能抄取可见事实，看不清时按原要求表示未知，不得补猜。"
                raise AIError("invalid_output") from None
            data = result.model_dump(mode="json", by_alias=True)
        else:
            if not isinstance(raw, dict) or not Draft202012Validator(schema).is_valid(raw):
                raise AIError("invalid_output")
            result = raw
            data = raw
        if run:
            run.image_readings.append(ImageReading(operation=operation, frames=frames, facts=data))
        return result

    try:
        return observe_image(prompt)
    except AIError as exc:
        if exc.code != "invalid_output" or output_correction is None:
            raise
    from documents.model_calls import model_call_scope

    with model_call_scope(ocr_step="correction"):
        return observe_image(prompt + "\n" + output_correction)


def read_detail(image: bytes, prompt: str, schema: type[_Reading], frame: EvidenceSource, *, context: tuple[bytes, EvidenceSource] | None = None) -> _Reading | ReadFailure:
    """Keep the other observations when a local follow-up fails."""
    from documents.ai import AIError

    frames = (frame, context[1]) if context else (frame,)
    run = active_clause.get()
    if run and run.supplied is not None and len(run.image_readings) < len(run.supplied.image_readings):
        stored = run.supplied.image_readings[len(run.image_readings)]
        if stored.failure and stored.operation == schema.__name__ and stored.frames == frames and not stored.facts:
            run.image_readings.append(stored)
            return stored.failure
    try:
        return transcribe([image, context[0]] if context else [image], prompt, schema, frames=frames)
    except AIError as exc:
        failure = ReadFailure.from_code(exc.code)
        if run:
            run.image_readings.append(ImageReading(operation=schema.__name__, frames=frames, facts={}, failure=failure))
        return failure


class VisualReadError(RuntimeError):
    """A technical failure after inspecting zero or more source locations."""

    def __init__(self, cause: Exception, sources: tuple[EvidenceSource, ...]) -> None:
        super().__init__("visual_read_failed")
        self.cause = cause
        self.sources = sources


@dataclass(frozen=True)
class VisualObservation:
    field: str
    coverage: str
    observed_value: Any
    source: EvidenceSource

    def matches(self, field: str, value: object) -> bool:
        coverage_matches = self.coverage == "complete" or value is None and self.coverage in {"partial", "unreadable"}
        return self.source.kind == "visual" and self.field == field and coverage_matches and type(self.observed_value) is type(value) and self.observed_value == value


@dataclass(frozen=True)
class VisualReading:
    values: dict[str, Any]
    unreadable: frozenset[str]
    sources: tuple[EvidenceSource, ...]
    unavailable_reason: str | None = None
    observations: tuple[VisualObservation, ...] = ()

    def witnesses(self, field: str, value: object) -> tuple[EvidenceSource, ...]:
        return tuple(dict.fromkeys(item.source for item in self.observations if item.source in self.sources and item.matches(field, value)))

    def state(self, field: str) -> Presence:
        """Report what the original establishes about one requested fact."""
        value = self.values.get(field)
        if isinstance(value, bool):
            if not self.witnesses(field, value):
                return "unknown"
            return "present" if value else "absent"
        return "unreadable" if field in self.unreadable else "unknown"


def observe(
    original: AuditInput,
    fields: dict[str, str],
    witness: Callable[..., None] | None = None,
    *,
    operation: str,
    cache: dict | None = None,
    existential_fields: Collection[str] = (),
    region: ExcelRange | PdfPage | None = None,
) -> VisualReading:
    """Send each source location to witness; report unreadable and unavailable facts separately."""
    from audit.checker_lib.visual_facts import read_original_visual_facts
    from audit.engine.checkers.ocr_visual_facts import unreadable_facts
    from audit.engine.checkers.pdf_presence import read_pdf_presence
    from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts

    sources: dict[EvidenceSource, None] = {}
    observations: list[VisualObservation] = []
    if cache is None:
        cache = {}

    def observe_at(locator, value, version=None, *, visual=False):
        field, coverage = locator.get("fact"), locator.get("coverage")
        has_observation = "observed_value" in locator
        observed_value = locator.get("observed_value")
        source = evidence_source(version or original.audit_id, locator, value, visual=visual)
        if region is not None and (source.locator != region or source.file_version_id != original.audit_id):
            return
        if witness is not None:
            witness(locator, value, version, visual=visual)
        sources[source] = None
        if visual and isinstance(field, str) and isinstance(coverage, str) and has_observation:
            observations.append(VisualObservation(field, coverage, observed_value, source))

    with unreadable_facts() as unreadable:
        try:
            if region is None and Path(original.file_url).suffix.lower() == ".pdf":
                values: dict[str, Any] = {name: read_pdf_presence(original, field=name, description=fields[name], witness=observe_at, cache=cache, operation=operation) for name in existential_fields}
                rest = {name: description for name, description in fields.items() if name not in values}
                if rest:
                    values.update(read_original_pdf_visual_facts(original, rest, observe_at, operation=operation, cache=cache))
            else:
                values = read_original_visual_facts(original, fields, observe_at, operation=operation, cache=cache, existential_fields=frozenset(existential_fields), region=region)
        except VisualFactsUnavailable as exc:
            return VisualReading(dict.fromkeys(fields), frozenset(unreadable), tuple(sources), str(exc), tuple(observations))
        except Exception as exc:
            raise VisualReadError(exc, tuple(sources)) from exc
    return VisualReading(values, frozenset(name for name in unreadable if values.get(name) is None), tuple(sources), observations=tuple(observations))


class OpticalReads:
    """Rebind only the requested image fields. The native reader owns the search domain."""

    def __init__(self, version: str, supplied: tuple[OpticalField, ...] | None):
        self.version = version
        self.supplied = supplied
        self.used: list[OpticalField] = []

    def page_flags(self, name: str, pages: Collection[int], reading: VisualReading | None) -> dict[int, Read[bool]]:
        """Bind each page's agreed Boolean before the caller joins fields by page."""
        observations: dict[int, dict[bool, EvidenceSource]] = {}
        if reading is not None:
            for value in (True, False):
                for source in reading.witnesses(name, value):
                    if source.file_version_id == self.version and isinstance(source.locator, PdfPage):
                        observations.setdefault(source.locator.page, {}).setdefault(value, source)
        flags: dict[int, Read[bool]] = {}
        for page in pages:
            candidates = observations.get(page, {})
            observed = Read(*next(iter(candidates.items()))) if len(candidates) == 1 else None
            fact = self.bind(name, lambda loc: isinstance(loc, PdfPage) and loc.page == page, observed)
            if isinstance(fact, Read) and isinstance(fact.raw, bool):
                flags[page] = fact
        return flags

    def page_flag(self, name: str, pages: int, reading: VisualReading | None, *, include_unread: bool = False) -> Read[bool] | Unread | None:
        """Bind a Boolean or a uniquely located unread page for this field."""
        from audit.models import PdfPage

        def within(loc: Locator) -> bool:
            return isinstance(loc, PdfPage) and 1 <= loc.page <= pages

        observed: Read[bool] | Unread | None = None
        if reading is not None:
            value = reading.values.get(name)
            if isinstance(value, bool):
                observed = next((Read(value, source) for source in reading.witnesses(name, value) if within(source.locator) and source.file_version_id == self.version), None)
            elif include_unread:
                sites = [source for source in reading.witnesses(name, None) if within(source.locator) and source.file_version_id == self.version]
                observed_locations = {item.source.locator for item in reading.observations if item.field == name}
                if sites and len(observed_locations) == 1:
                    observed = Unread("原件位置未证实该字段的读取值", sites[0])
        item = self.bind(name, within, observed)
        if include_unread and isinstance(item, Unread) and item.source is not None:
            return item
        return item if isinstance(item, Read) and isinstance(item.raw, bool) else None

    def bind(self, name: str, accept: Callable[[Locator], bool], observed: Read[Any] | Unread | None = None, *, version: str | None = None) -> Read[Any] | Unread:
        from audit.engine.checkers.ocr_visual_facts import optical_value_error

        version = version or self.version
        item = None
        if self.supplied is not None:
            item = next((f for f in self.supplied if f.source.file_version_id == version and f.name == name and accept(f.source.locator)), None)
        elif observed is not None and observed.source is not None:
            item = OpticalField(name=name, value=observed.raw if isinstance(observed, Read) else None, source=observed.source)
        if item is None or item.source.file_version_id != version or item.source.kind != "visual" or not accept(item.source.locator):
            return Unread("该字段尚无可核对的原件见证")
        if item.value is not None and optical_value_error(name, item.value):
            return Unread("该字段不是所请求的观察类型")
        self.used.append(item)
        if item.value is None:
            return Unread("原件位置未证实该字段的读取值", item.source)
        return Read(item.value, item.source)


def read_visual_fields(
    item: AuditInput, fields: dict[str, str], *, native: bool, existential_fields: Collection[str] = (), region: ExcelRange | PdfPage | None = None
) -> tuple[VisualReading, ReadAbort | None]:
    """Keep located facts when a visual read stops or the model is unavailable."""
    try:
        reading = observe(item, fields, operation="uaes_original_visual_facts", existential_fields=existential_fields, region=region)
    except VisualReadError as exc:
        cause = exc.cause
        reading = VisualReading(dict.fromkeys(fields), frozenset(), exc.sources)
        return reading, read_failure(cause, native=native)
    return reading, unread_field(reading.unavailable_reason) if reading.unavailable_reason is not None else None

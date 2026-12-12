"""Read named visual facts from a frozen original, retaining the source locations."""

from __future__ import annotations

from collections.abc import Callable, Collection
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeAlias, TypeVar, overload

from documents.original import Original

from audit.contracts import AuditInput, EvidenceSource
from audit.models import ModelObservation
from audit.tools.read import evidence_source, retain_source

Presence: TypeAlias = Literal["present", "absent", "unreadable", "unknown"]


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
        return cache[key]
    pixels = render()
    # At most four immutable views of at most 4 MiB each, per target.
    if len(pixels[0]) <= 4 * 1024 * 1024:
        if len(cache) >= 4:
            del cache[next(iter(cache))]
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


@overload
def transcribe(images: list[bytes], prompt: str, schema: type[_Reading], *, name: str = "transcription", output_correction: str | None = None) -> _Reading: ...


@overload
def transcribe(images: list[bytes], prompt: str, schema: dict, *, name: str = "transcription", output_correction: str | None = None) -> dict: ...


def transcribe(images: list[bytes], prompt: str, schema: dict | type[_Reading], *, name: str = "transcription", output_correction: str | None = None) -> dict | _Reading:
    """Transcribe the supplied original images. Only an invalid answer can trigger a supplied correction."""
    from documents.ai import AIError

    from audit.engine.checkers.ocr_visual_facts import request_ocr_visual_facts
    from audit.engine.runtime import get_runtime

    runtime = get_runtime()
    request = getattr(runtime, "read_ocr_visual_facts", None) if runtime is not None else request_ocr_visual_facts
    if not callable(request):
        raise VisualFactsUnavailable("当前运行环境不能读取原件图像。")
    from jsonschema import Draft202012Validator
    from pydantic import ValidationError

    # Variable field inventories have a runtime schema. Fixed operations use the declared output type.
    response_schema = {"name": name, "schema": schema if isinstance(schema, dict) else schema.model_json_schema()}

    def observe_image(instructions: str) -> dict | _Reading:
        answer = request(images=images, prompt=instructions, response_schema=response_schema)
        if not isinstance(schema, dict):
            try:
                return schema.model_validate(answer)
            except ValidationError:
                raise AIError("invalid_output") from None
        if not isinstance(answer, dict) or not Draft202012Validator(schema).is_valid(answer):
            raise AIError("invalid_output")
        return answer

    try:
        return observe_image(prompt)
    except AIError as exc:
        if exc.code != "invalid_output" or output_correction is None:
            raise
    return observe_image(prompt + "\n" + output_correction)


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
        return self.source.kind == "visual" and self.field == field and self.coverage == "complete" and type(self.observed_value) is type(value) and self.observed_value == value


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
) -> VisualReading:
    """Send each source location to witness; report unreadable and unavailable facts separately."""
    from audit.checker_lib.visual_facts import read_original_visual_facts
    from audit.engine.checkers.ocr_visual_facts import unreadable_facts
    from audit.engine.checkers.pdf_presence import read_pdf_presence
    from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts

    sources: list[EvidenceSource] = []
    observations: list[VisualObservation] = []
    if cache is None:
        cache = {}

    def observe_at(locator, value, version=None, *, visual=False):
        field, coverage = locator.get("fact"), locator.get("coverage")
        has_observation = "observed_value" in locator
        observed_value = locator.get("observed_value")
        if witness is not None:
            witness(locator, value, version, visual=visual)
        source = evidence_source(version or original.audit_id, locator, value, visual=visual)
        retain_source(sources, source)
        if visual and isinstance(field, str) and isinstance(coverage, str) and has_observation:
            observations.append(VisualObservation(field, coverage, observed_value, source))

    with unreadable_facts() as unreadable:
        try:
            if Path(original.file_url).suffix.lower() == ".pdf":
                values: dict[str, Any] = {name: read_pdf_presence(original, field=name, description=fields[name], witness=observe_at, cache=cache, operation=operation) for name in existential_fields}
                rest = {name: description for name, description in fields.items() if name not in values}
                if rest:
                    values.update(read_original_pdf_visual_facts(original, rest, observe_at, operation=operation, cache=cache))
            else:
                values = read_original_visual_facts(original, fields, observe_at, operation=operation, cache=cache, existential_fields=frozenset(existential_fields))
        except VisualFactsUnavailable as exc:
            return VisualReading(dict.fromkeys(fields), frozenset(unreadable), tuple(sources), str(exc), tuple(item for item in observations if item.source in sources))
        except Exception as exc:
            raise VisualReadError(exc, tuple(sources)) from exc
    return VisualReading(values, frozenset(name for name in unreadable if values.get(name) is None), tuple(sources), observations=tuple(item for item in observations if item.source in sources))

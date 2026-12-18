"""Original document capabilities shared by an accepted checker run."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

from audit.engine.rule_engine.context import ReadAbort
from audit.engine.rule_engine.contracts import Decision
from audit.engine.runtime import bind_runtime, model_request_time
from documents.contracts import ConversionArtifact, FileRef
from documents.conversion import convert_pdf_to_excel_auto
from documents.excel import load_excel_workbook
from documents.model_calls import model_call_scope

if TYPE_CHECKING:
    from audit.tools.scan_transcription import Manifest


class CheckerRuntime:
    """Per-run reads and receipts. Failed external operations are not retried.

    Development's legacy fixed replay stays offline by default. Unified audit
    callers explicitly enable tools inside the initiating user's model scope.
    """

    def __init__(
        self,
        *,
        allow_model_tools: bool = False,
        model_wait: Callable[[], AbstractContextManager[None]] = nullcontext,
        inference_slots: int | None = None,
        on_read_estimate: Callable[[int], None] | None = None,
    ) -> None:
        self.allow_model_tools = allow_model_tools
        self.on_read_estimate = on_read_estimate
        self.inference_slots = inference_slots
        self._model_wait = model_wait
        self._waiting = ContextVar("detached_model_wait", default=False)
        self._cache: dict[Any, Any] = {}
        self._failed: dict[Any, BaseException] = {}
        self._closeables: list[Any] = []
        self._scan_files = ExitStack()
        self._scratch: Path | None = None

    @contextmanager
    def model_wait(self) -> Iterator[None]:
        """Release original access once, on the thread that rendered the whole batch."""
        if self._waiting.get():
            yield
            return
        with self._model_wait():
            token = self._waiting.set(True)
            try:
                yield
            finally:
                self._waiting.reset(token)

    def _once(self, key: Any, operation: Callable[[], Any]) -> Any:
        if key in self._failed:
            raise self._failed[key]
        if key not in self._cache:
            try:
                self._cache[key] = operation()
            except BaseException as exc:
                self._failed[key] = exc
                raise
        return self._cache[key]

    def cache_text_observation(self, key: Any, operation: Callable[[], Any]) -> Any:
        """Reuse identical successful text-model observations across clauses in one round without caching per-clause deadline errors."""
        if key not in self._cache:
            self._cache[key] = operation()
        return self._cache[key]

    def cache_image_observation(self, key: Any, operation: Callable[[], Any]) -> Any:
        """Reuse identical successful vision-model observations across clauses and suite targets in one round without caching deadline errors."""
        if key not in self._cache:
            self._cache[key] = operation()
        return self._cache[key]

    def load_workbook_auto(self, file_ref: FileRef) -> Any:
        if Path(file_ref.location).suffix.lower() == ".pdf":
            raise ReadAbort(Decision.UNABLE, "PDF 必须提供本次文件的 PdfSpec")
        key = ("workbook", str(Path(file_ref.location).resolve()))
        if key not in self._cache:
            workbook = self._once(key, lambda: load_excel_workbook(file_ref.location))
            self._closeables.append(workbook)
        return self._cache[key]

    def convert_pdf_to_excel(self, file_ref: FileRef, *, enable_cache: bool = True, spec: Any = None, doc_type: object | None = None) -> ConversionArtifact:
        spec_key = spec.model_dump_json() if hasattr(spec, "model_dump_json") else repr(spec)
        key = ("pdf_conversion", str(Path(file_ref.location).resolve()), enable_cache, spec_key, str(doc_type))

        def prepare() -> ConversionArtifact:
            artifact = convert_pdf_to_excel_auto(file_ref, enable_cache=enable_cache, spec=spec, doc_type=doc_type)
            self._closeables.append(artifact)
            return artifact.model_copy(update={"temp_files": []})

        return self._once(key, prepare)

    def read_ocr_visual_facts(self, *, images: list[bytes], prompt: str, response_schema: dict[str, Any]) -> dict[str, Any]:
        if not self.allow_model_tools:
            raise ReadAbort(Decision.UNABLE, "固定 checker 没有可重放的 OCR 视觉观察，需补充证据")
        from audit.engine.checkers.ocr_visual_facts import request_ocr_visual_facts
        from documents.ocr.observation import current_ocr_observation

        key = ("ocr", current_ocr_observation(), tuple(hashlib.sha256(image).hexdigest() for image in images), prompt, json.dumps(response_schema, sort_keys=True))

        def request() -> dict[str, Any]:
            with self.model_wait(), model_request_time():
                return request_ocr_visual_facts(images=images, prompt=prompt, response_schema=response_schema)

        return self._once(key, request)

    def readable_pdf(self, path: str | Path) -> tuple[str, Manifest]:
        """The copy of a PDF whose scanned table pages the vision model transcribed, once per content in this run.

        The original is returned if no page was transcribed. Standard preparation can span several bounded reads.
        """
        from audit.tools.scan_transcription import Manifest, transcribe_scanned_pages

        source = Path(path)
        if not self.allow_model_tools or source.suffix.lower() != ".pdf":
            return str(source), Manifest()
        digest = hashlib.sha256(source.read_bytes()).hexdigest()

        def prepare() -> tuple[Path | None, Manifest]:
            if self._scratch is None:
                self._scratch = Path(tempfile.mkdtemp(prefix="ppap-readable-"))
            output = self._scratch / f"{digest}.pdf"
            with model_request_time(), model_call_scope(scan_source=digest):
                manifest = transcribe_scanned_pages(source, output)
            return (output if manifest.transcribed else None), manifest

        copy, manifest = self._once(("readable_pdf", digest), prepare)
        return str(copy or source), manifest

    def frozen_pdf(self, version: str, rebuild: Callable[[ExitStack], tuple[str, Manifest]]) -> tuple[str, Manifest]:
        """One frozen scan per original. Every clause must still match its observations."""
        return self._once(("frozen_pdf", version), lambda: rebuild(self._scan_files))

    def close(self) -> None:
        for item in self._closeables:
            close = getattr(item, "close", None)
            if callable(close):
                close()
        self._closeables.clear()
        self._scan_files.close()
        self._cache.clear()
        self._failed.clear()
        if self._scratch is not None:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None


@contextmanager
def verification_runtime() -> Iterator[None]:
    """Share only this execution's original reads and conversions, without model access."""
    with closing(CheckerRuntime()) as runtime, bind_runtime(runtime):
        yield

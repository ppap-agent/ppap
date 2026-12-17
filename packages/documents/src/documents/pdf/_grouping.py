"""Page grouping helpers for PDF extraction."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Protocol

from .spec import GroupingMode, GroupingSpec, TitleSectionRule, UnmatchedPagePolicy


class PageTextExtractor(Protocol):
    def extract_pages_text(self, file_content: bytes) -> list[str]: ...


@dataclass(frozen=True)
class ResolvedPageGroup:
    pages: tuple[int, ...]
    label: str | None = None
    diagnostics: tuple[str, ...] = ()
    matched_pages: tuple[int, ...] = ()  # Zero-based title matches, excluding pages that only inherited the section.


def group_pages(
    file_content: bytes,
    *,
    page_count: int,
    grouping: GroupingSpec,
    pdf_extractor: PageTextExtractor,
) -> list[ResolvedPageGroup]:
    if page_count <= 0:
        return []

    if grouping.mode == GroupingMode.ALL_PAGES:
        return [ResolvedPageGroup(pages=tuple(range(page_count)))]

    if grouping.mode == GroupingMode.EXPLICIT_RANGES:
        return _group_explicit_ranges(grouping.explicit_ranges, page_count)

    if grouping.mode == GroupingMode.TITLE_SECTIONS:
        page_texts = pdf_extractor.extract_pages_text(file_content)
        if grouping.section_rules:
            return _group_title_sections_with_rules(page_texts, page_count, grouping.section_rules, grouping.unmatched_page_policy)
        return _group_title_sections(page_texts, page_count, grouping.title_markers, grouping.stop_markers)

    return [ResolvedPageGroup(pages=tuple(range(page_count)))]


def _group_explicit_ranges(explicit_ranges: Iterable[tuple[int, int]], page_count: int) -> list[ResolvedPageGroup]:
    groups: list[ResolvedPageGroup] = []
    for start, end in explicit_ranges:
        s = max(0, min(start, page_count - 1))
        e = max(0, min(end, page_count - 1))
        if e < s:
            s, e = e, s
        pages = tuple(range(s, e + 1))
        if pages:
            groups.append(ResolvedPageGroup(pages=pages))
    return groups


def _group_title_sections(
    page_texts: list[str],
    page_count: int,
    title_markers: tuple[str, ...],
    stop_markers: tuple[str, ...],
) -> list[ResolvedPageGroup]:
    groups: list[ResolvedPageGroup] = []
    current: list[int] = []

    for idx in range(page_count):
        text = page_texts[idx] if idx < len(page_texts) else ""
        has_title = any(marker in text for marker in title_markers)
        has_stop = any(marker in text for marker in stop_markers) if stop_markers else False

        if has_title:
            if current:
                groups.append(ResolvedPageGroup(pages=tuple(current), matched_pages=(current[0],)))
            current = [idx]
        elif current:
            current.append(idx)

        if current and has_stop:
            groups.append(ResolvedPageGroup(pages=tuple(current), matched_pages=(current[0],)))
            current = []

    if current:
        groups.append(ResolvedPageGroup(pages=tuple(current), matched_pages=(current[0],)))

    return [group for group in groups if group.pages]


def _group_title_sections_with_rules(
    page_texts: list[str],
    page_count: int,
    section_rules: tuple[TitleSectionRule, ...],
    unmatched_policy: UnmatchedPagePolicy,
) -> list[ResolvedPageGroup]:
    groups: list[ResolvedPageGroup] = []
    normalized_rules = [_normalize_rule(rule) for rule in section_rules]
    has_headings = any(rule.heading for rule in normalized_rules)

    current_pages: list[int] = []
    matched_pages: list[int] = []
    current_label: str | None = None
    current_instance: str | None = None
    current_diagnostics: list[str] = []

    def flush_group() -> None:
        nonlocal current_label, current_instance
        if current_pages:
            groups.append(
                ResolvedPageGroup(
                    pages=tuple(current_pages),
                    label=current_label,
                    diagnostics=tuple(current_diagnostics),
                    matched_pages=tuple(matched_pages),
                )
            )
        current_pages.clear()
        matched_pages.clear()
        current_label = None
        current_instance = None
        current_diagnostics.clear()

    for page_index in range(page_count):
        text = page_texts[page_index] if page_index < len(page_texts) else ""
        texts, headings = _title_views(text, has_headings)
        matches = list(_section_matches(normalized_rules, texts, headings))

        if matches:
            selected, instance = matches[0]
            changed = current_instance and instance and current_instance != instance
            if current_label != selected.label or changed or _matches(texts, selected.restart_any_of, selected.restart_all_of):
                flush_group()
            current_label = selected.label
            current_instance = instance or current_instance
            current_pages.append(page_index)
            matched_pages.append(page_index)
            matched_labels = list(dict.fromkeys(rule.label for rule, _ in matches))
            if len(matched_labels) > 1:
                current_diagnostics.append(f"page={page_index + 1} matched multiple section rules; selected='{selected.label}', candidates={matched_labels}")
            continue

        if unmatched_policy == UnmatchedPagePolicy.ERROR:
            raise ValueError(f"grouping unmatched page at page={page_index + 1} with unmatched_page_policy=error")

        if current_pages:
            current_pages.append(page_index)
            continue

        current_pages.append(page_index)
        current_label = "Unknown"
        current_diagnostics.append(f"page={page_index + 1} did not match any section rule; started fallback Unknown group")

    flush_group()
    return [group for group in groups if group.pages]


def _normalize_rule(rule: TitleSectionRule) -> TitleSectionRule:
    return TitleSectionRule(
        label=rule.label.strip(),
        any_of=tuple(_normalize_text(token) for token in rule.any_of if token.strip()),
        all_of=tuple(_normalize_text(token) for token in rule.all_of if token.strip()),
        restart_any_of=tuple(_normalize_text(token) for token in rule.restart_any_of if token.strip()),
        restart_all_of=tuple(_normalize_text(token) for token in rule.restart_all_of if token.strip()),
        heading=rule.heading,
    )


def _section_matches(rules: list[TitleSectionRule], texts: tuple[str, ...], headings: tuple[str, ...]) -> Iterable[tuple[TitleSectionRule, str | None]]:
    for rule in rules:
        if (rule.any_of or rule.all_of) and not _matches(texts, rule.any_of, rule.all_of):
            continue
        if rule.heading is None:
            yield rule, None
            continue
        for line in headings:
            if match := rule.heading.fullmatch(line):
                yield rule, match.groupdict().get("instance")
                break


def _matches(texts: tuple[str, ...], any_of: tuple[str, ...], all_of: tuple[str, ...]) -> bool:
    def present(token: str) -> bool:
        return any(token in text for text in texts)

    return bool(any_of or all_of) and (not any_of or any(map(present, any_of))) and all(map(present, all_of))


_HAN_GAP = re.compile(r"(?<=[\u3400-\u4dbf\u4e00-\u9fff]) (?=[\u3400-\u4dbf\u4e00-\u9fff])")


def _title_views(text: str, has_headings: bool) -> tuple[tuple[str, ...], tuple[str, ...]]:
    # Fold width before removing single letter spaces, but keep line breaks,
    # column gaps and punctuation distinct until after this step. Some rules
    # also name separate fields, so keep their original separators available.
    text = unicodedata.normalize("NFKC", text)
    tight = _HAN_GAP.sub("", text)
    views = (_normalize_text(text),) if tight == text else (_normalize_text(text), _normalize_text(tight))
    lines = tuple(_normalize_text(line) for line in tight.splitlines()) if has_headings else ()
    return views, lines


_PUNCT_TRANSLATION = str.maketrans(
    {
        ",": " ",
        ".": " ",
        ";": " ",
        ":": " ",
        "!": " ",
        "?": " ",
        "，": " ",
        "。": " ",
        "；": " ",
        "：": " ",
        "！": " ",
        "？": " ",
        "、": " ",
        "（": " ",
        "）": " ",
        "(": " ",
        ")": " ",
        "【": " ",
        "】": " ",
        "[": " ",
        "]": " ",
        "《": " ",
        "》": " ",
        "<": " ",
        ">": " ",
        "-": " ",
        "_": " ",
        "/": " ",
        "\\": " ",
        "|": " ",
        '"': " ",
        "'": " ",
        "“": " ",
        "”": " ",
        "‘": " ",
        "’": " ",
        "·": " ",
    }
)


def _normalize_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).lower().translate(_PUNCT_TRANSLATION)
    return " ".join(normalized.split())

"""Read the score notation selected by the frozen PFMEA clause and derive its extremum."""

import re
from enum import StrEnum

_SCORE_PREFIXES = re.compile(r"([SOCsoc])\s*[:：]\s*(.*?)(?=(?:[\n\r]+\s*[SOCsoc]\s*[:：])|$)", re.S)


def _dimension_score(text: str) -> int | None:
    brackets = re.findall(r"[（(]\s*(\d{1,2})\s*[）)]", text)
    if brackets:
        return int(brackets[-1])
    tail = re.search(r"(\d{1,2})\s*[。；;，,、]?\s*$", text)
    return int(tail[1]) if tail else None


def _severity(text: str) -> tuple[tuple[int, ...], str]:
    if re.search(r"[SOCsoc]\s*[:：]", text):
        segments = {match[1].upper(): match[2].strip() for match in _SCORE_PREFIXES.finditer(text)}
        missing = {"S", "O", "C"} - segments.keys()
        if missing:
            return (), f"失效影响内容缺少维度前缀{'、'.join(sorted(missing))}"
        scores = [score for part in segments.values() if (score := _dimension_score(part)) is not None]
        return (tuple(scores), "") if scores else ((), "失效影响未注明严重度")
    dimensions = [part for part in re.split(r"[，,;:：/\n\r]+", text) if part.strip()]
    if len(dimensions) < 3:
        return (), "失效影响内容不包含三个维度"
    bracket_scores = [int(value) for value in re.findall(r"[（(]\s*(\d{1,2})\s*[）)]", text)]
    scores = bracket_scores or [score for part in re.split(r"[，,;；\n\r]+", text) if (score := _dimension_score(part)) is not None]
    return (tuple(scores), "") if len(scores) >= 3 else ((), "失效影响未注明各维度的严重度")


def _detection(text: str) -> tuple[tuple[int, ...], str]:
    text = re.sub(r"\d+[.、]", "", text.replace("\n", "").replace("\r", ""))
    segments = [part.strip() for part in re.split(r"[;；]+", text) if part.strip()]
    if not segments:
        return (), "现行探测措施未填写"
    scores: list[int] = []
    for part in segments:
        brackets = re.findall(r"[（(]\s*(10|[1-9])\s*[）)]", part)
        if brackets:
            scores.extend(map(int, brackets))
            continue
        tail = re.search(r"(?<!\d)(10|[1-9])\s*[。；;，,、]?\s*$", part)
        if not tail:
            return (), "现行探测措施未逐项标注探测度D"
        scores.append(int(tail[1]))
    return tuple(scores), ""


DIMENSIONS = (
    ("内部", "工厂内", "厂内", "内"),
    ("客户工厂", "主机厂", "OEM", "顾客工厂"),
    ("最终用户", "用户", "终端用户", "消费者"),
)
BRACKET_SCORE = re.compile(r"[（(]\s*(\d+)\s*[）)]")


def _named_dimensions(text: str) -> tuple[tuple[int, ...], str]:
    text = "".join(text.split())
    starts = []
    for aliases in DIMENSIONS:
        positions = [text.find(alias) for alias in aliases if alias in text]
        if not positions:
            return (), "未逐项填写括号内的分值"
        starts.append(min(positions))
    if len(set(starts)) != len(DIMENSIONS):
        return (), "未逐项填写括号内的分值"
    bounds = sorted(starts) + [len(text)]
    scores = []
    for start, end in zip(bounds, bounds[1:]):
        found = BRACKET_SCORE.findall(text[start:end])
        if not found:
            return (), "未逐项填写括号内的分值"
        scores.append(max(map(int, found)))
    return tuple(scores), ""


def _bracketed_measures(text: str) -> tuple[tuple[int, ...], str]:
    text = "".join(text.split())
    scores = BRACKET_SCORE.findall(text)
    rest = BRACKET_SCORE.split(text)[-1]
    if not scores or re.sub(r"[，,;；。.、/:：]", "", rest):
        return (), "未逐项填写括号内的分值"
    return tuple(map(int, scores)), ""


class PfmeaScoreFormula(StrEnum):
    MAX_SEVERITY = "pfmea_max_severity"
    MIN_DETECTION = "pfmea_min_detection"

    MAX_NAMED_DIMENSIONS = "pfmea_named_dimensions_max"
    MIN_BRACKETED_MEASURES = "pfmea_bracketed_measures_min"

    @property
    def maximum(self) -> bool:
        return self in (self.MAX_SEVERITY, self.MAX_NAMED_DIMENSIONS)

    def scores(self, description: str) -> tuple[tuple[int, ...], str]:
        return {
            self.MAX_SEVERITY: _severity,
            self.MIN_DETECTION: _detection,
            self.MAX_NAMED_DIMENSIONS: _named_dimensions,
            self.MIN_BRACKETED_MEASURES: _bracketed_measures,
        }[self](description)

    def expected(self, scores: tuple[int, ...]) -> int:
        return max(scores) if self.maximum else min(scores)

"""PDF文件内容提取器"""

import logging
from itertools import groupby
from pathlib import Path
from typing import Iterable, List, NamedTuple, Optional, Set, Union

from documents.contracts.geometry import PdfGridFrame
from documents.files.printed import printed_blocks, printed_text, printed_text_blocks

from .base import BaseExtractor, ExtractionError

logger = logging.getLogger(__name__)


class TextBox(NamedTuple):
    """表示PDF中的文本框"""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    page: int


class CharacterBox(NamedTuple):
    """表示PDF中的单个字符"""

    char: str
    x0: float
    y0: float
    x1: float
    y1: float
    page: int
    font_name: str
    font_size: float


class SpanBox(NamedTuple):
    """表示PDF中的文本片段"""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    page: int
    font_name: str
    font_size: float
    font_flags: int


class WordBox(NamedTuple):
    """表示PDF中的单词级文本片段"""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    page: int


class PDFExtractor(BaseExtractor):
    """PDF文件内容提取器"""

    def __init__(self) -> None:
        super().__init__()

    @property
    def supported_extensions(self) -> Set[str]:
        return {".pdf"}

    def extract_text_boxes(
        self,
        file_content: bytes,
        file_path: Optional[Union[str, Path]] = None,
        *,
        selected_pages: Optional[Iterable[int]] = None,
    ) -> List[TextBox]:
        """提取可见文字块，坐标与表格的旋转方向一致。"""
        import fitz

        try:
            boxes = []
            with fitz.open(stream=file_content, filetype="pdf") as document:
                for number in self._resolve_selected_page_numbers(len(document), selected_pages):
                    page = document[number]
                    frame = PdfGridFrame.from_page(page)
                    for block in printed_text_blocks(page):
                        if text := block[4].strip():
                            x0, y0, x1, y1 = frame.to_grid(block[:4])
                            boxes.append(TextBox(text, x0, y0, x1, y1, number))
            return boxes
        except Exception as e:
            raise ExtractionError(f"PDF文本框提取失败: {str(e)}", file_type="PDF", original_error=e)

    def extract_layout_boxes(self, file_content: bytes, *, selected_pages: Iterable[int] | None, split: bool) -> tuple[list[SpanBox], list[WordBox], list[CharacterBox]]:
        """Cell assignment and cross-cell splitting use the same visible spans."""
        import fitz

        spans: list[SpanBox] = []
        words: list[WordBox] = []
        characters: list[CharacterBox] = []
        with fitz.open(stream=file_content, filetype="pdf") as document:
            for number in self._resolve_selected_page_numbers(len(document), selected_pages):
                page = document[number]
                frame = PdfGridFrame.from_page(page)
                for block in printed_blocks(page, raw=split):
                    for line in block["lines"]:
                        for span in line["spans"]:
                            text = "".join(char["c"] for char in span["chars"]) if split else span["text"]
                            if not text.strip():
                                continue
                            x0, y0, x1, y1 = frame.to_grid(span["bbox"])
                            spans.append(SpanBox(text.strip(), x0, y0, x1, y1, number, span["font"], span["size"], span["flags"]))
                            if not split:
                                continue
                            for space, group in groupby(span["chars"], key=lambda char: char["c"].isspace()):
                                if space:
                                    continue
                                bounds = fitz.Rect()
                                letters = []
                                for char in group:
                                    x0, y0, x1, y1 = frame.to_grid(char["bbox"])
                                    characters.append(CharacterBox(char["c"], x0, y0, x1, y1, number, span["font"], span["size"]))
                                    bounds |= fitz.Rect(x0, y0, x1, y1)
                                    letters.append(char["c"])
                                words.append(WordBox("".join(letters), bounds.x0, bounds.y0, bounds.x1, bounds.y1, number))
        return spans, words, characters

    def extract_pages_text(self, file_content: bytes, file_path: Optional[Union[str, Path]] = None) -> List[str]:
        """提取PDF文档的所有页面文本内容

        Args:
            file_content: PDF文件的二进制内容
            file_path: 可选的文件路径

        Returns:
            str: 提取的文本内容

        Raises:
            ExtractionError: 当PDF解析失败时抛出
        """
        try:
            import fitz  # PyMuPDF

            logger.debug(f"开始提取PDF页面文本，文件大小: {len(file_content)} bytes")

            pdf_document = fitz.open(stream=file_content, filetype="pdf")
            text_content = []

            for page_num in range(len(pdf_document)):
                page = pdf_document[page_num]
                text_content.append(printed_text(page))

            pdf_document.close()

            if len(text_content) == 0:
                logger.warning("PDF文档中未提取到文本内容")
                return []

            return text_content

        except ImportError as e:
            raise ExtractionError("PDF提取器依赖库未安装", file_type="PDF", original_error=e)
        except Exception as e:
            raise ExtractionError(f"PDF页面文本提取失败: {str(e)}", file_type="PDF", original_error=e)

    def _resolve_selected_page_numbers(
        self,
        page_count: int,
        selected_pages: Optional[Iterable[int]],
    ) -> Iterable[int]:
        if selected_pages is None:
            return range(page_count)

        normalized = sorted({page_num for page_num in (int(page) for page in selected_pages) if 0 <= page_num < page_count})
        return normalized

    def extract_text(self, file_content: bytes, file_path: Optional[Union[str, Path]] = None) -> str:
        """提取PDF文档的文本内容

        Args:
            file_content: PDF文件的二进制内容
            file_path: 可选的文件路径

        Returns:
            str: 提取的文本内容

        Raises:
            ExtractionError: 当PDF解析失败时抛出
        """
        try:
            extract_pages = self.extract_pages_text(file_content, file_path)
            result = "\n".join(extract_pages)
            if not result.strip():
                logger.warning("PDF文档中未提取到文本内容")
                return ""
            logger.debug(f"成功提取PDF文本内容，长度: {len(result)}")
            return result

        except ImportError as e:
            raise ExtractionError("PDF提取器依赖库未安装", file_type="PDF", original_error=e)
        except Exception as e:
            raise ExtractionError(f"PDF文本提取失败: {str(e)}", file_type="PDF", original_error=e)

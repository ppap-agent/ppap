"""PDF文件内容提取器"""

import logging
from pathlib import Path
from typing import Any, Iterable, List, NamedTuple, Optional, Set, Union

from documents.contracts.geometry import PdfGridFrame

from .base import BaseExtractor, ExtractionError

logger = logging.getLogger(__name__)


def _page_text_dict(page: Any, mode: str) -> dict[str, Any]:
    value = page.get_text(mode)
    if not isinstance(value, dict):
        raise TypeError(f"expected PyMuPDF get_text({mode!r}) to return dict")
    return value


def _page_words(page: Any) -> list[Any]:
    value = page.get_text("words")
    if not isinstance(value, list):
        raise TypeError("expected PyMuPDF get_text('words') to return list")
    return value


def _page_plain_text(page: Any) -> str:
    value = page.get_text()
    if not isinstance(value, str):
        raise TypeError("expected PyMuPDF get_text() to return str")
    return value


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
        """提取PDF文档的文本框信息

        Args:
            file_content: PDF文件的二进制内容
            file_path: 可选的文件路径
            selected_pages: 可选的 0-based 页码集合；为 None 时提取全部页面

        Returns:
            List[TextBox]: 文本框列表，包含位置和内容信息

        Raises:
            ExtractionError: 当PDF解析失败时抛出
        """
        try:
            text_boxes = self._extract_text_boxes_pymupdf(file_content, selected_pages=selected_pages)
            logger.debug(f"使用 PyMuPDF 成功提取 {len(text_boxes)} 个文本框")
            return text_boxes
        except Exception as e:
            logger.error(f"PyMuPDF 提取文本框失败: {e}")
            raise ExtractionError(f"PDF文本框提取失败: {str(e)}", file_type="PDF", original_error=e)

    def extract_character_boxes(
        self,
        file_content: bytes,
        file_path: Optional[Union[str, Path]] = None,
        *,
        selected_pages: Optional[Iterable[int]] = None,
    ) -> List[CharacterBox]:
        """提取PDF文档的字符级信息，用于精确定位和处理相邻文本

        Args:
            file_content: PDF文件的二进制内容
            file_path: 可选的文件路径

        Returns:
            List[CharacterBox]: 字符框列表，包含每个字符的位置和样式信息

        Raises:
            ExtractionError: 当PDF解析失败时抛出
        """
        try:
            import fitz

            character_boxes = []
            pdf_document = fitz.open(stream=file_content, filetype="pdf")

            page_numbers = self._resolve_selected_page_numbers(len(pdf_document), selected_pages)
            for page_num in page_numbers:
                page = pdf_document[page_num]
                # 获取页面上的文本详细信息，包括字符级别
                text_dict = _page_text_dict(page, "dict")

                for block in text_dict.get("blocks", []):
                    if "lines" in block:  # 文本块
                        for line in block["lines"]:
                            for span in line.get("spans", []):
                                span_text = span.get("text", "")
                                span_bbox = span.get("bbox", [0, 0, 0, 0])
                                font_name = span.get("font", "")
                                font_size = span.get("size", 0)

                                if span_text:
                                    # 计算每个字符的大概位置
                                    char_width = (span_bbox[2] - span_bbox[0]) / len(span_text) if len(span_text) > 0 else 0

                                    for i, char in enumerate(span_text):
                                        char_x0 = span_bbox[0] + i * char_width
                                        char_x1 = char_x0 + char_width

                                        character_boxes.append(
                                            CharacterBox(
                                                char=char,
                                                x0=char_x0,
                                                y0=span_bbox[1],
                                                x1=char_x1,
                                                y1=span_bbox[3],
                                                page=page_num,
                                                font_name=font_name,
                                                font_size=font_size,
                                            )
                                        )

            pdf_document.close()
            logger.debug(f"成功提取 {len(character_boxes)} 个字符框")
            return character_boxes

        except ImportError:
            raise ImportError("PyMuPDF (fitz) 库未安装")
        except Exception as e:
            raise ExtractionError(f"字符框提取失败: {str(e)}", file_type="PDF", original_error=e)

    def extract_word_boxes(
        self,
        file_content: bytes,
        file_path: Optional[Union[str, Path]] = None,
        *,
        selected_pages: Optional[Iterable[int]] = None,
    ) -> List[WordBox]:
        """提取PDF文档的单词级文本片段，并处理页面旋转。"""
        try:
            import fitz

            word_boxes: List[WordBox] = []
            pdf_document = fitz.open(stream=file_content, filetype="pdf")
            page_numbers = self._resolve_selected_page_numbers(len(pdf_document), selected_pages)

            for page_num in page_numbers:
                page = pdf_document[page_num]
                frame = PdfGridFrame.from_page(page)

                words = _page_words(page)
                for word_info in words:
                    if len(word_info) < 5:
                        continue
                    word_text = str(word_info[4] or "").strip()
                    if not word_text:
                        continue

                    bbox = [
                        float(word_info[0]),
                        float(word_info[1]),
                        float(word_info[2]),
                        float(word_info[3]),
                    ]
                    transformed_bbox = frame.to_grid(bbox)
                    word_boxes.append(
                        WordBox(
                            text=word_text,
                            x0=transformed_bbox[0],
                            y0=transformed_bbox[1],
                            x1=transformed_bbox[2],
                            y1=transformed_bbox[3],
                            page=page_num,
                        )
                    )

            pdf_document.close()
            logger.debug(f"成功提取 {len(word_boxes)} 个单词框")
            return word_boxes

        except Exception as e:
            raise ExtractionError(f"单词框提取失败: {str(e)}", file_type="PDF", original_error=e)

    def extract_span_boxes(
        self,
        file_content: bytes,
        file_path: Optional[Union[str, Path]] = None,
        *,
        selected_pages: Optional[Iterable[int]] = None,
    ) -> List[SpanBox]:
        """提取PDF文档的文本片段信息，比文本框更精细，并处理页面旋转

        Args:
            file_content: PDF文件的二进制内容
            file_path: 可选的文件路径
            selected_pages: 可选的 0-based 页码集合；为 None 时提取全部页面

        Returns:
            List[SpanBox]: 文本片段列表，包含位置和样式信息，坐标已根据页面旋转调整
        """
        try:
            import fitz

            span_boxes = []
            pdf_document = fitz.open(stream=file_content, filetype="pdf")

            page_numbers = self._resolve_selected_page_numbers(len(pdf_document), selected_pages)
            for page_num in page_numbers:
                page = pdf_document[page_num]

                # 获取页面旋转角度和尺寸信息
                frame = PdfGridFrame.from_page(page)

                text_dict = _page_text_dict(page, "dict")

                for block in text_dict.get("blocks", []):
                    if "lines" in block:  # 文本块
                        for line in block["lines"]:
                            for span in line.get("spans", []):
                                span_text = span.get("text", "").strip()
                                if span_text:
                                    bbox = span.get("bbox", [0, 0, 0, 0])

                                    # 应用坐标变换以处理页面旋转
                                    transformed_bbox = frame.to_grid(bbox)

                                    span_boxes.append(
                                        SpanBox(
                                            text=span_text,
                                            x0=transformed_bbox[0],
                                            y0=transformed_bbox[1],
                                            x1=transformed_bbox[2],
                                            y1=transformed_bbox[3],
                                            page=page_num,
                                            font_name=span.get("font", ""),
                                            font_size=span.get("size", 0),
                                            font_flags=span.get("flags", 0),
                                        )
                                    )

            pdf_document.close()
            logger.debug(f"成功提取 {len(span_boxes)} 个文本片段")
            return span_boxes

        except Exception as e:
            raise ExtractionError(f"文本片段提取失败: {str(e)}", file_type="PDF", original_error=e)

    def extract_precise_character_boxes(
        self,
        file_content: bytes,
        file_path: Optional[Union[str, Path]] = None,
        *,
        selected_pages: Optional[Iterable[int]] = None,
    ) -> List[CharacterBox]:
        """使用PyMuPDF的更精确方法提取字符级信息，并处理页面旋转

        这个方法使用PyMuPDF的get_text("rawdict")来获得更精确的字符位置信息

        Args:
            file_content: PDF文件的二进制内容
            file_path: 可选的文件路径

        Returns:
            List[CharacterBox]: 精确的字符框列表，坐标已根据页面旋转调整
        """
        try:
            import fitz

            character_boxes = []
            pdf_document = fitz.open(stream=file_content, filetype="pdf")

            page_numbers = self._resolve_selected_page_numbers(len(pdf_document), selected_pages)
            for page_num in page_numbers:
                page = pdf_document[page_num]

                # 获取页面旋转和尺寸信息
                frame = PdfGridFrame.from_page(page)

                # 使用rawdict获得更精确的字符信息
                raw_dict = _page_text_dict(page, "rawdict")

                for block in raw_dict.get("blocks", []):
                    if "lines" in block:
                        for line in block["lines"]:
                            for span in line.get("spans", []):
                                font_name = span.get("font", "")
                                font_size = span.get("size", 0)
                                chars_info = span.get("chars", [])

                                for char_info in chars_info:
                                    char = char_info.get("c", "")
                                    bbox = char_info.get("bbox", [0, 0, 0, 0])

                                    if char and char.strip():  # 跳过空白字符
                                        # 应用坐标变换以处理页面旋转
                                        transformed_bbox = frame.to_grid(bbox)

                                        character_boxes.append(
                                            CharacterBox(
                                                char=char,
                                                x0=transformed_bbox[0],
                                                y0=transformed_bbox[1],
                                                x1=transformed_bbox[2],
                                                y1=transformed_bbox[3],
                                                page=page_num,
                                                font_name=font_name,
                                                font_size=font_size,
                                            )
                                        )

            pdf_document.close()
            logger.debug(f"使用精确方法成功提取 {len(character_boxes)} 个字符框")
            return character_boxes

        except ImportError:
            raise ImportError("PyMuPDF (fitz) 库未安装")
        except Exception as e:
            # 如果精确方法失败，回退到基本方法
            logger.warning(f"精确字符提取失败，回退到基本方法: {e}")
            return self.extract_character_boxes(file_content, file_path, selected_pages=selected_pages)

    def _extract_text_boxes_pymupdf(
        self,
        file_content: bytes,
        *,
        selected_pages: Optional[Iterable[int]] = None,
    ) -> List[TextBox]:
        """使用 PyMuPDF 提取文本框，并处理页面旋转"""
        try:
            import fitz

            text_boxes = []
            pdf_document = fitz.open(stream=file_content, filetype="pdf")

            page_numbers = self._resolve_selected_page_numbers(len(pdf_document), selected_pages)
            for page_num in page_numbers:
                page = pdf_document[page_num]

                # 获取页面旋转和尺寸信息
                frame = PdfGridFrame.from_page(page)

                # 获取页面上的文本块
                text_dict = _page_text_dict(page, "dict")

                for block in text_dict.get("blocks", []):
                    if "lines" in block:  # 文本块
                        # 收集块中的所有文本
                        block_text = ""
                        for line in block["lines"]:
                            for span in line.get("spans", []):
                                block_text += span.get("text", "")
                            block_text += "\n"

                        block_text = block_text.strip()
                        if block_text:
                            bbox = block.get("bbox", [0, 0, 0, 0])

                            # 应用坐标变换以处理页面旋转
                            transformed_bbox = frame.to_grid(bbox)

                            text_boxes.append(
                                TextBox(
                                    text=block_text,
                                    x0=transformed_bbox[0],
                                    y0=transformed_bbox[1],
                                    x1=transformed_bbox[2],
                                    y1=transformed_bbox[3],
                                    page=page_num,
                                )
                            )

            pdf_document.close()
            return text_boxes

        except ImportError:
            raise ImportError("PyMuPDF (fitz) 库未安装")
        except Exception as e:
            raise ExtractionError(f"PyMuPDF 文本框提取失败: {str(e)}", file_type="PDF", original_error=e)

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
                text_content.append(_page_plain_text(page))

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

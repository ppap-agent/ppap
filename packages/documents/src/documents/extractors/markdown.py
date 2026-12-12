"""Markdown 文本提取器。"""

import logging
from pathlib import Path
from typing import Optional, Set, Union

from .base import BaseExtractor, ExtractionError

logger = logging.getLogger(__name__)


class MarkdownExtractor(BaseExtractor):
    """Markdown 文本提取器。"""

    @property
    def supported_extensions(self) -> Set[str]:
        return {".md", ".markdown"}

    def extract_text(self, file_content: bytes, file_path: Optional[Union[str, Path]] = None) -> str:
        """提取 Markdown 文本内容。"""
        encodings = ("utf-8-sig", "utf-8", "gb18030", "gbk")
        for encoding in encodings:
            try:
                return file_content.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise ExtractionError("Markdown 文本解码失败", file_type="Markdown")

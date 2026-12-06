"""PowerPoint文档内容提取器"""

import logging
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Optional, Set, Union

from .base import BaseExtractor, ExtractionError

logger = logging.getLogger(__name__)


def convert_binary_presentation(content: bytes) -> bytes:
    """Verify the PowerPoint OLE stream before invoking the local converter."""
    import olefile

    from documents.office_conversion import convert_office
    from documents.word.legacy import OLE_COMPOUND_FILE_MAGIC, LegacyDocConversionError, LegacyDocConversionLimits

    if len(content) > LegacyDocConversionLimits().max_input_bytes:
        raise LegacyDocConversionError("input_too_large", "PowerPoint 原件超过本地转换大小限制")
    if not content.startswith(OLE_COMPOUND_FILE_MAGIC):
        raise ValueError("不是有效的 PowerPoint 97–2003 文件")
    with olefile.OleFileIO(BytesIO(content)) as original:
        if not original.exists("PowerPoint Document"):
            raise ValueError("不是有效的 PowerPoint 97–2003 文件")
    return convert_office(content, source_suffix="ppt", target_suffix="pptx", output_filter="pptx:Impress MS PowerPoint 2007 XML", label="PowerPoint")


def slide_texts(content: bytes) -> list[str]:
    """Read each slide in order, preserving blank slides for citation numbering."""
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    def shape_texts(shapes):
        for shape in shapes:
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                yield from shape_texts(shape.shapes)
            elif shape.has_text_frame:
                yield shape.text.strip()
            elif shape.has_table:
                for row in shape.table.rows:
                    for cell in row.cells:
                        if not cell.is_spanned:
                            yield cell.text.strip()

    return ["\n".join(filter(None, shape_texts(slide.shapes))) for slide in Presentation(BytesIO(content)).slides]


class PowerPointExtractor(BaseExtractor):
    """PowerPoint文档内容提取器"""

    @property
    def supported_extensions(self) -> Set[str]:
        return {".pptx", ".ppt"}

    def extract_text(self, file_content: bytes, file_path: Optional[Union[str, Path]] = None) -> str:
        """提取PowerPoint文档的文本内容

        Args:
            file_content: PowerPoint文件的二进制内容
            file_path: 可选的文件路径

        Returns:
            str: 提取的文本内容

        Raises:
            ExtractionError: 当PowerPoint解析失败时抛出
        """
        try:
            from documents.word.legacy import OLE_COMPOUND_FILE_MAGIC

            path = Path(file_path) if file_path is not None else None
            if (path is not None and path.suffix.lower() == ".ppt") or (path is None and file_content.startswith(OLE_COMPOUND_FILE_MAGIC)):
                file_content = convert_binary_presentation(file_content)
            result = "\n\n".join(filter(None, slide_texts(file_content)))

            if not result:
                logger.warning("PowerPoint文档中未提取到文本内容")
                return ""

            logger.debug(f"PowerPoint文本提取成功，内容长度: {len(result)} 字符")
            return result

        except ImportError as e:
            raise ExtractionError("PowerPoint提取器依赖库未安装", file_type="PowerPoint", original_error=e)
        except Exception as e:
            raise ExtractionError(
                f"PowerPoint文本提取失败: {str(e)}",
                file_type="PowerPoint",
                original_error=e,
            )

    def extract_metadata(self, file_content: bytes, file_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
        """提取PowerPoint文档的元数据

        Args:
            file_content: PowerPoint文件的二进制内容
            file_path: 可选的文件路径

        Returns:
            Dict[str, Any]: 包含PowerPoint元数据的字典
        """
        try:
            import zipfile
            from xml.etree import ElementTree as ET

            metadata = {"file_size": len(file_content), "format": "PowerPoint"}

            # 尝试从.pptx文件中提取元数据
            if file_path and str(file_path).lower().endswith(".pptx"):
                try:
                    with zipfile.ZipFile(BytesIO(file_content), "r") as pptx_zip:
                        # 读取核心属性
                        if "docProps/core.xml" in pptx_zip.namelist():
                            core_xml = pptx_zip.read("docProps/core.xml")
                            root = ET.fromstring(core_xml)

                            # 定义命名空间
                            namespaces = {
                                "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
                                "dc": "http://purl.org/dc/elements/1.1/",
                                "dcterms": "http://purl.org/dc/terms/",
                            }

                            # 提取属性
                            title = root.find(".//dc:title", namespaces)
                            if title is not None:
                                metadata["title"] = title.text or ""

                            creator = root.find(".//dc:creator", namespaces)
                            if creator is not None:
                                metadata["author"] = creator.text or ""

                            created = root.find(".//dcterms:created", namespaces)
                            if created is not None:
                                metadata["creation_date"] = created.text or ""

                            modified = root.find(".//dcterms:modified", namespaces)
                            if modified is not None:
                                metadata["modification_date"] = modified.text or ""

                        # 统计幻灯片数量
                        slide_files = [f for f in pptx_zip.namelist() if f.startswith("ppt/slides/slide") and f.endswith(".xml")]
                        metadata["slide_count"] = len(slide_files)

                except Exception as e:
                    logger.warning(f"无法从PowerPoint文档中提取详细元数据: {str(e)}")

            return metadata

        except Exception as e:
            logger.error(f"PowerPoint元数据提取失败: {str(e)}")
            return {
                "format": "PowerPoint",
                "file_size": len(file_content),
                "error": str(e),
            }

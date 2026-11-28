"""UAES U13: production sample photo (PHOTO:1).

The class below adds the clause method to the UAES photo reader, which carries every format a submitted
photo may come in. The verdict reads only the file's leading bytes: no model is involved.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

from audit.checker_lib.excel_agent import rule
from audit.checker_lib.uaes import records
from audit.checker_lib.uaes.native import UaesSourceAgent

# The image formats the clause lists, by their leading bytes.
SIGNATURES = (
    (b"\xff\xd8\xff", "JPEG"),
    (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"BM", "BMP"),
    (b"II*\x00", "TIFF"),
    (b"MM\x00*", "TIFF"),
)


# Formats recognised only to name them in the basis; none of them passes.
OTHERS = (
    (b"%PDF", "PDF文档"),
    (b"PK\x03\x04", "Office文档（xlsx/docx等压缩容器）"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "Office文档（xls/doc等旧版容器）"),
    (b"GIF8", "GIF图像"),
)


MEDIA = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".gif", ".emf", ".wmf", ".webp")


def kind_of(head: bytes) -> tuple[str | None, str]:
    """(the listed image format, or None; a name for the basis)."""
    for magic, name in SIGNATURES:
        if head.startswith(magic):
            return name, name
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return None, "WebP图像"
    for magic, name in OTHERS:
        if head.startswith(magic):
            return None, name
    return None, "无法识别的文件类型"


def embedded_images(path: Path, head: bytes) -> int | None:
    """How many image objects a document container holds; None when not counted (legacy Office containers)."""
    try:
        if head.startswith(b"%PDF"):
            import fitz

            with fitz.open(path) as document:
                return len({image[0] for page in document for image in page.get_images(full=True)})
        if head.startswith(b"PK\x03\x04"):
            with zipfile.ZipFile(path) as archive:
                return sum(1 for name in archive.namelist() if "/media/" in name and name.lower().endswith(MEDIA))
    except Exception:
        return None
    return None


class UaesPhoto(UaesSourceAgent):
    # U13:1 asks for an image file; a PDF is not one.
    SUPPORTED_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})

    @rule("可读取照片载体与人工确认提示")
    def rule_1(self):
        from documents.photo_inputs import validate_photo_input

        path = Path(self.audit_file.file_url)
        result = validate_photo_input(path.name, path.read_bytes())
        message = "需人工确认样品照片是否符合要求；可读取图片不代表照片内容正确。"
        if result["state"] == "valid":
            self.witness({"kind": "file_version"}, f"已安全解码{result['image_count']}幅图像。")
            return "PASS", message
        return ("ERR" if result["state"] == "error" else "UNABLE"), "；".join(result["reasons"]) + "；" + message

    @rule("生产件样品照片按文件头判定图片格式")
    def photo_1(self):
        path = Path(self.audit_file.file_url)
        data = path.read_bytes()
        name = path.name
        if len(data) < 4:
            return "NG", f"文件{name}为{len(data)}字节，文件头不足4字节，无法判型，属文件对象不可获取，请补交原始图片文件。"
        listed, found = kind_of(data[:16])
        self.witness({"kind": "file_version", "bytes": "0-15"}, f"文件头：{data[:8].hex(' ')}（{found}）")
        if listed is not None:
            return "PASS", f"文件{name}的文件头为{listed}格式，属条文所列图片格式（jpg／jpeg／png／bmp／tif／tiff）。"
        if found in {"WebP图像", "GIF图像", "无法识别的文件类型"}:
            return "NG", f"文件{name}的文件头为{found}，不属条文所列图片格式（jpg／jpeg／png／bmp／tif／tiff），扩展名不作为依据。"
        count = embedded_images(path, data[:16])
        inside = f"该容器内含{count}个图像对象，" if count else "" if count == 0 else "容器内的图像对象未统计，"
        return "NG", f"文件{name}为{found}，载体不符：非图片容器不能代替图片文件，{inside}建议供应商改交原始图片文件（整改指向是改交载体，不是重拍照片）。"

    READER = records

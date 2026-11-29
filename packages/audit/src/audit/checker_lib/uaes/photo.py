"""Original format and embedded objects named by the UAES sample-photo rule."""

from dataclasses import dataclass

from documents.files.signature import embedded_image_count, signature
from documents.original import Original

from audit.checker_lib.uaes.evidence import original_evidence
from audit.clauses import UnreadableOriginal
from audit.contracts import AuditEvidence
from audit.tools.read import evidence_source

FORMATS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif", ".pdf", ".xlsx", ".xlsm", ".xls", ".docx", ".doc"})
_IMAGE_SUFFIXES = {"JPEG": ("jpg", "jpeg"), "PNG": ("png",), "BMP": ("bmp",), "TIFF": ("tif", "tiff"), "GIF": ("gif",), "WebP": ("webp",)}
_FORMAT_NAMES = {"PDF": "PDF文档", "ZIP": "Office文档（xlsx/docx等压缩容器）", "OLE": "Office文档（xls/doc等旧版容器）", "GIF": "GIF图像", "WebP": "WebP图像"}


@dataclass(frozen=True)
class PhotoHeader:
    size: int
    format: str | None
    description: str
    embedded: int | None
    evidence: AuditEvidence


def read_header(doc: Original) -> PhotoHeader:
    try:
        content = doc.content
    except OSError as exc:
        raise UnreadableOriginal("无法读取照片原件，未取得审核结论。", None) from exc
    head = content[:16]
    fmt = signature(head)
    description = _FORMAT_NAMES.get(fmt, fmt) if fmt else "无法识别的文件类型"
    locator = {"kind": "file_version"}
    if head:
        locator["bytes"] = f"0-{len(head) - 1}"
    excerpt = f"文件头：{head[:8].hex(' ')}（{description}）" if head else "原件长度为 0 字节"
    source = evidence_source(doc.file_version_id, locator, excerpt)
    suffix = doc.path.suffix.lower()[1:]
    if fmt in _IMAGE_SUFFIXES:
        # The clause identifies an image by its bytes. Keep the original filename in the reason.
        suffixes = _IMAGE_SUFFIXES[fmt]
        suffix = suffix if suffix in suffixes else suffixes[0]
    elif fmt == "PDF":
        suffix = "pdf"
    evidence = original_evidence(suffix, (source,))
    return PhotoHeader(len(content), fmt, description, embedded_image_count(content, fmt), evidence)

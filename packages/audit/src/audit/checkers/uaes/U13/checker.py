"""UAES production sample photo."""

from audit.checker_lib.uaes.evidence import original_evidence
from audit.clauses import clause
from audit.contracts import AuditEvidence
from audit.proofs import FileFormat, SearchRole
from audit.tools.binary import FileHeader

_FORMATS = "jpg／jpeg／png／bmp／tif／tiff"
_OBJECT_QUOTE = "文件为 0 字节、或文件头不足 4 字节无法判型的，属文件对象不可获取，按不通过处理并提示补交原始图片文件"
_CARRIER_QUOTE = "提交的生产件样品照片文件必须为图片格式（jpg／jpeg／png／bmp／tif／tiff）；文件属于图片格式时通过，否则不通过。"


@clause(
    "PHOTO:1",
    title="生产件样品照片按文件头判定图片格式",
    obligations=FileFormat(
        minimum_bytes=4,
        encodings=frozenset({"JPEG", "PNG", "BMP", "TIFF"}),
        incomplete=SearchRole("original-object", _OBJECT_QUOTE, f"补交可读的原始照片文件，格式为{_FORMATS}之一"),
        unsupported=SearchRole("image-carrier", _CARRIER_QUOTE, f"改交图片格式的原始照片文件，格式为{_FORMATS}之一。即便文档内含照片，也只需改交载体，无须重拍。"),
    ),
)
def clause_1(header: FileHeader) -> AuditEvidence:
    return original_evidence(header.suffix, (header.source,))

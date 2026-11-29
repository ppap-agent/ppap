"""UAES production sample photo."""

from audit.checker_lib.uaes.evidence import original_evidence
from audit.clauses import Verdict, clause, ng, ok
from audit.contracts import GroupContextInput
from audit.tools.binary import read_header
from documents.original import Original

FORMATS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif", ".pdf", ".xlsx", ".xlsm", ".xls", ".docx", ".doc"})


@clause("PHOTO:1", title="生产件样品照片按文件头判定图片格式", formats=FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    observed = read_header(doc)
    evidence = original_evidence(observed.suffix, (observed.source,))
    name = doc.path.name
    if observed.size < 4:
        return ng(f"文件{name}为{observed.size}字节，文件头不足4字节，无法判型，属文件对象不可获取，请补交原始图片文件。", evidence)
    if observed.format in {"JPEG", "PNG", "BMP", "TIFF"}:
        return ok(f"文件{name}的文件头为{observed.format}格式，属条文所列图片格式（jpg／jpeg／png／bmp／tif／tiff）。", evidence)
    if observed.format not in {"PDF", "ZIP", "OLE"}:
        return ng(f"文件{name}的文件头为{observed.description}，不属条文所列图片格式（jpg／jpeg／png／bmp／tif／tiff），扩展名不作为依据。", evidence)
    count = observed.embedded
    inside = f"该容器内含{count}个图像对象，" if count else "" if count == 0 else "容器内的图像对象未统计，"
    return ng(f"文件{name}为{observed.description}，载体不符：非图片容器不能代替图片文件，{inside}建议供应商改交原始图片文件（整改指向是改交载体，不是重拍照片）。", evidence)

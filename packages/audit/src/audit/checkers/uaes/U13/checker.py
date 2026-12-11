"""UAES production sample photo."""

from audit.checker_lib.uaes.evidence import original_evidence
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Violated
from audit.tools.batch import original_name
from audit.tools.binary import read_header
from documents.original import Original

_FORMATS = "jpg／jpeg／png／bmp／tif／tiff"
# What the supplier submitted, in plain words, for a non-picture container.
_KINDS = {"PDF": "PDF文档", "ZIP": "ZIP压缩容器（如xlsx、docx、zip）", "OLE": "OLE复合文档容器（如xls、doc）"}
_OBJECT_QUOTE = "文件为 0 字节、或文件头不足 4 字节无法判型的，属文件对象不可获取，按不通过处理并提示补交原始图片文件"
_CARRIER_QUOTE = "提交的生产件样品照片文件必须为图片格式（jpg／jpeg／png／bmp／tif／tiff）；文件属于图片格式时通过，否则不通过。"


@clause("PHOTO:1", title="生产件样品照片按文件头判定图片格式")
def clause_1(doc: Original, batch: GroupContextInput) -> PreparedProof:
    observed = read_header(doc)
    evidence = original_evidence(observed.suffix, (observed.source,))
    name = original_name(batch.by_audit_id[doc.file_version_id])
    scope = ReadScope(total=1, checked=1, searched_sources=(observed.source,))
    if observed.size < 4:
        defect = ScopeDefect(
            point_id="original-object",
            requirement=f"补交可读的原始照片文件，格式为{_FORMATS}之一",
            observation=f"文件{name}为{observed.size}字节，文件头不足4字节，无法判型，属文件对象不可获取，请补交原始图片文件",
            rule_quote=_OBJECT_QUOTE,
            scope=scope,
            sources=(observed.source,),
        )
        return PreparedProof(ClauseProof(outcomes=(Violated(defect=defect),), scope=scope), evidence)
    # A container with embedded pictures does not satisfy the requirement for a picture original.
    if observed.format in {"JPEG", "PNG", "BMP", "TIFF"}:
        passed = f"文件{name}的文件头为{observed.format}格式，属条文所列图片格式（{_FORMATS}）"
        return PreparedProof(ClauseProof(outcomes=(Met(witnesses=(observed.source,), summary=passed),), scope=scope), evidence)
    if observed.format in {"PDF", "ZIP", "OLE"}:
        count = observed.embedded
        inside = f"该容器内含{count}个图像对象，" if count else "" if count == 0 else "容器内的图像对象未统计，"
        failure = f"文件{name}为{_KINDS[observed.format]}，载体不符：非图片容器不能代替图片文件，{inside}建议供应商改交原始图片文件（整改指向是改交载体，不是重拍照片）"
    else:
        failure = f"文件{name}的文件头为{observed.description}，不属条文所列图片格式（{_FORMATS}），扩展名不作为依据"
    defect = ScopeDefect(
        point_id="image-carrier",
        requirement=f"改交图片格式的原始照片文件，格式为{_FORMATS}之一；.pdf／.xlsx／.xls／.docx 等文档容器即使内含照片也不算",
        observation=failure,
        rule_quote=_CARRIER_QUOTE,
        scope=scope,
        sources=(observed.source,),
    )
    return PreparedProof(ClauseProof(outcomes=(Violated(defect=defect),), scope=scope), evidence)

"""UAES production sample photo."""

from dataclasses import replace

from audit.checker_lib.uaes.evidence import original_evidence
from audit.clauses import Verdict, clause, ng
from audit.contracts import GroupContextInput
from audit.tools.audit_diagnostics import condition_failure, diagnosed
from audit.tools.batch import original_name
from audit.tools.binary import read_header
from audit.tools.rules import require
from documents.original import Original

_FORMATS = "jpg／jpeg／png／bmp／tif／tiff"
# What the supplier submitted, in plain words, for a non-picture container.
_KINDS = {"PDF": "PDF文档", "ZIP": "ZIP压缩容器（如xlsx、docx、zip）", "OLE": "OLE复合文档容器（如xls、doc）"}


@clause("PHOTO:1", title="生产件样品照片按文件头判定图片格式")
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    observed = read_header(doc)
    evidence = original_evidence(observed.suffix, (observed.source,))
    name = original_name(batch.by_audit_id[doc.file_version_id])
    if observed.size < 4:
        return diagnosed(
            ng(f"文件{name}为{observed.size}字节，文件头不足4字节，无法判型，属文件对象不可获取，请补交原始图片文件。", evidence),
            condition_failure(
                point_id="original-object",
                requirement=f"补交可读的原始照片文件，格式为{_FORMATS}之一",
                observation="文件是空的" if observed.size == 0 else f"文件只有{observed.size}字节，不是完整的图片",
                sources=(observed.source,),
            ),
            complete=True,
        )
    # A container with embedded pictures does not satisfy the requirement for a picture original.
    supported = observed.format in {"JPEG", "PNG", "BMP", "TIFF"}
    if observed.format in {"PDF", "ZIP", "OLE"}:
        count = observed.embedded
        inside = f"该容器内含{count}个图像对象，" if count else "" if count == 0 else "容器内的图像对象未统计，"
        failure = f"文件{name}为{_KINDS[observed.format]}，载体不符：非图片容器不能代替图片文件，{inside}建议供应商改交原始图片文件（整改指向是改交载体，不是重拍照片）。"
    else:
        failure = f"文件{name}的文件头为{observed.description}，不属条文所列图片格式（jpg／jpeg／png／bmp／tif／tiff），扩展名不作为依据。"
    decision = require(
        supported,
        passed=f"文件{name}的文件头为{observed.format}格式，属条文所列图片格式（jpg／jpeg／png／bmp／tif／tiff）。",
        failed=failure,
        unknown=f"文件{name}未取得可核实的文件头，需人工复核。",
    )
    if not supported:
        decision = diagnosed(
            decision,
            condition_failure(
                point_id="image-carrier",
                requirement=f"改交图片格式的原始照片文件，格式为{_FORMATS}之一；.pdf／.xlsx／.xls／.docx 等文档容器即使内含照片也不算",
                observation=f"文件实际是{_KINDS.get(observed.format, observed.description)}" if observed.format else f"文件头不属于{_FORMATS}中的任何一种",
                sources=(observed.source,),
            ),
            complete=True,
        )
    return replace(decision, evidence=evidence)

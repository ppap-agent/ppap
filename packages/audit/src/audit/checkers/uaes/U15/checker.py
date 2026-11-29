"""TA:1 is the conjunction of six observations on the scoped original and its typed same-round counterpart."""

from dataclasses import replace
from pathlib import Path

from audit.checker_lib.source_facts import UnknownFact
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.trial import AREAS, CHOICES, COUNTERPART_KINDS, COUNTERPART_LABELS, CUSTOMER_HEADINGS, FLOW, FORMATS, PART_LABELS, ROLES, ROUTING_AREA, SUPPLIER_HEADINGS
from audit.checker_lib.uaes.trial import FormMarks, labelled_identifiers, part_key
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict, clause, ng, ok, unable
from audit.contracts import GroupContextInput
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files, version_of
from audit.tools.compare import all_of, missing, same_unique
from audit.tools.read import read_form_text
from audit.tools.rules import require, rule_all
from audit.tools.visual import is_present
from documents.original import Original


@clause("TA:1", title="试装单区域、流程、结论勾选、UAES签字与试装零件号", formats=FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    text = read_form_text(doc)
    form = FormMarks(
        text,
        reads,
        sections=AREAS,
        state_section=ROUTING_AREA,
        states=FLOW,
        choices=CHOICES,
        roles=ROLES,
        party_prefix="uaes",
        party_headings=CUSTOMER_HEADINGS,
        other_party_headings=SUPPLIER_HEADINGS,
    )
    findings: list[Verdict] = []

    def absent(description: str) -> Verdict:
        text.cite_scope(reads.record)
        return unable("原件仍有未读内容，尚未核实" + description, None) if text.unread else ng("原件中没有" + description, None)

    for required, observed, label in ((AREAS, form.areas, "试装单"), (FLOW, form.flow, "流转记录")):
        absent_words = missing(required, observed)
        words = "、".join(f"“{word}”" for word in absent_words or required)
        findings.append(absent(label + "中的" + words) if absent_words else ok(label + "有" + words, None))

    for label, positive, negative in CHOICES:
        marks = form.picks.get(label, set())
        if len(marks) > 1 or (True, True) in marks:
            findings.append(unable(f"“{label}”的勾选不唯一，需人工复核", None))
        elif (False, True) in marks:
            findings.append(ng(f"{label}勾选的是“{negative}”", None))
        elif (True, False) in marks:
            findings.append(ok(f"{label}勾选“{positive}”", None))
        else:
            findings.append(absent(f"“{label}”的勾选"))

    present = [role for role in ROLES if role in form.roles]
    if not present:
        findings.append(absent("UAES工艺、质量、项目工程师签字栏"))
    elif len(present) < 2 and not text.unread:
        findings.append(absent("至少两个UAES责任职能签字栏"))
    else:
        fields = {role: f"UAES侧“{role}”职能栏有手写签名或电子签章；打印体姓名、空白、只写“/”或“N/A”为false；供应商方签字不算。" for role in present}
        reading, error = read_visual_fields(batch.by_audit_id[doc.file_version_id], fields, native=False)
        reads.include(reading.sources)
        if error:
            findings.append(error)
        elif not reading.sources:
            findings.append(unable("尚无可定位的UAES签署依据", None))
        else:
            states = {role: is_present(reading.state(role), unreadable=None) for role in present}
            signed = all_of(states.values())
            if signed is False:
                unsigned = "、".join(role for role, state in states.items() if state is False)
                unknown = "、".join(role for role, state in states.items() if state is None)
                findings.append(ng(f"UAES侧{unsigned}栏未签，请补签" + (f"；尚未核实{unknown}栏的签署" if unknown else ""), None))
            elif signed is None or len(present) < 2 or (len(present) != len(ROLES) and text.unread):
                findings.append(unable("尚未核实UAES侧全部适用的签字栏及其签署", None))
            else:
                findings.append(ok("UAES侧" + "、".join(present) + "栏均已签署", None))

    peers = related_files(batch, doc.file_version_id, COUNTERPART_KINDS, customer="UAES")
    unavailable = has_unavailable_counterpart(batch, COUNTERPART_KINDS, customer="UAES")
    if not peers:
        findings.append(unable("同批件号基准已提交但无法读取，尚不能完成比对。" if unavailable else "没有读到可比对的送审件号基准或同批 PSW 客户零件号", None))
    else:
        try:
            own = labelled_identifiers(doc, PART_LABELS, reads)
            basis = set()
            for item in peers:
                counterpart = Original(version_of(item), Path(item.file_url))
                values = labelled_identifiers(counterpart, COUNTERPART_LABELS, reads)
                if not values:
                    raise UnknownFact(f"未能从《{original_name(item)}》读取客户零件号")
                basis.update(values)
        except UnknownFact as exc:
            findings.append(unable(str(exc), None))
        except Exception:
            findings.append(Verdict("ERR", "无法读取件号比对所需的原件。", None))
        else:
            detail = f"试装单件号“{'、'.join(sorted(own)) or '未读到'}”；同批PSW客户零件号“{'、'.join(sorted(basis))}”（{'、'.join(map(original_name, peers))}）"
            same = same_unique(own, basis, key=part_key)
            unresolved = "；尚不能确定唯一的对比对象"
            if same is True and unavailable:
                same = None
                unresolved = "；还有已提交但无法读取的件号基准，尚不能确定唯一的对比对象"
            findings.append(
                require(
                    same,
                    passed=detail + "；仅归一全半角、空格和连字符后逐字相同",
                    failed=detail + "；比对源错配",
                    unknown=detail + unresolved,
                )
            )

    return replace(rule_all(*findings), evidence=reads.evidence, scope=reads.scope)

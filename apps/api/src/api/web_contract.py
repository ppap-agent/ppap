"""FastAPI wire schemas consumed by the Web client.

These types describe HTTP JSON only. UI-only state belongs in apps/web.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from fastapi import FastAPI
from product.standard_policy import StandardExecutionPolicy
from pydantic import ConfigDict, Field, TypeAdapter

FindingStatus = Literal["PASS", "NG", "ERR", "UNABLE", "NA"]
MaterialRole = Literal["target", "reference"]
CoverageState = Literal["mapped", "unsupported", "executed", "execution_error"]
ProgressPhase = Literal["reading", "planning", "checking", "validating"]


def _inline_schema(schema_type) -> dict[str, Any]:
    raw = TypeAdapter(schema_type).json_schema()
    definitions = raw.pop("$defs", {})

    def resolve(value):
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if not isinstance(value, dict):
            return value
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref.rsplit("/", 1)[-1]
            if name == "EngineRuleBody":
                return {"$ref": "#/components/schemas/EngineRuleBody"}
            return resolve(definitions[name])
        return {key: resolve(item) for key, item in value.items() if key != "$defs"}

    return resolve(raw)


def openapi_body(schema_type, *, required: bool = True) -> dict[str, Any]:
    """Document a JSON body without replacing the route's existing dict parsing."""
    return {
        "requestBody": {
            "required": required,
            "content": {"application/json": {"schema": _inline_schema(schema_type)}},
        }
    }


class PublicConfig(TypedDict):
    git_sha: str
    profile: str
    api_url: str
    feishu_app_id: str
    current_access: str
    usage_charge_enabled: bool
    login: str
    personal_drive_upload: bool


class IdentityPublic(TypedDict):
    provider: str
    app_id: str
    tenant_key: str
    subject: str


class PrincipalPublic(TypedDict):
    user_id: str
    tenant_id: str
    membership: str
    display_name: str
    identity: IdentityPublic


class AddonSession(PrincipalPublic):
    session_token: str


class WritebackTarget(TypedDict):
    available: bool
    provider: NotRequired[str]
    object_kind: NotRequired[str]


class FileVersion(TypedDict):
    file_id: str
    id: str
    original_filename: str
    status: str
    content_type: str
    byte_size: int
    sha256: str | None
    origin: NotRequired[WritebackTarget]


class FileCreateRequest(TypedDict):
    original_filename: str
    byte_size: int
    content_type: str
    request_id: NotRequired[str]
    sha256: NotRequired[str]
    feishu_folder_token: NotRequired[str]


class FileFinalizeRequest(TypedDict, total=False):
    sha256: str


class Metadata(TypedDict):
    """Recognized file information: part is the part name, not its number."""

    customer: str | None
    model: str | None
    part: str | None
    part_number: NotRequired[str | None]
    project: NotRequired[str | None]


class Rule(TypedDict):
    id: str
    title: str
    kind: str
    created_at: str
    predecessor_id: str | None
    type: str | None
    rule_profile: str | None
    customers: list[str] | None
    models: list[str] | None
    parts: list[str] | None
    customer_scope: Literal["all", "restricted", "unconfirmed"]
    suite_key: NotRequired[str]
    preset_key: NotRequired[str]
    clause_count: NotRequired[int]


class RuleItem(TypedDict):
    id: str
    category: str
    priority: str | None
    rule_to_check: str
    type_of_rule: str
    # Default severity carried by the rule (rule package v1.5 severity; PRD §2.11 五); absent means ungraded.
    severity: NotRequired[Literal["A", "B", "C"]]


class EngineRuleBody(TypedDict):
    suite_key: NotRequired[str]
    suite_revision_id: NotRequired[str]
    checker_binding: NotRequired[dict[str, str]]
    title: NotRequired[str]
    preset_key: NotRequired[str]
    appendix: NotRequired[list[dict[str, Any]]]
    kind: Literal["engine"]
    type: str
    rule_profile: NotRequired[str]
    customers: NotRequired[list[str]]
    models: NotRequired[list[str]]
    parts: NotRequired[list[str]]
    rules: list[RuleItem]


class PresenceRuleBody(TypedDict):
    kind: Literal["presence"]


class BoundRule(TypedDict):
    id: str
    title: str
    body: EngineRuleBody | PresenceRuleBody


class RuleDetail(TypedDict):
    id: str
    title: str
    created_at: str
    body: EngineRuleBody | PresenceRuleBody
    customer_scope: Literal["all", "restricted", "unconfirmed"]
    source_file_id: str | None
    source_file_version_id: str | None
    predecessor_id: NotRequired[str | None]
    created_by: NotRequired[str | None]
    case_context: NotRequired[CaseContext]


class RulesList(TypedDict):
    rules: list[Rule]


class JobError(TypedDict):
    error: str


class FileAnalysisRequest(TypedDict):
    request_id: str
    source_file_id: str
    source_file_version_id: str


class FileValidationScope(TypedDict):
    customer_preference: Literal["UAES"]
    preset_key: Literal["U13"]


class FileValidationRequest(FileAnalysisRequest):
    scope: NotRequired[FileValidationScope | None]
    resume_attempt: NotRequired[int]


class AuditCheckerVerification(TypedDict):
    """Sample validation as frozen at Round acceptance, separate from findings."""

    suite_revision_id: str
    suite_revision_number: int | None
    status: Literal["verified", "unverified"]
    samples_not_rerun: bool
    notice: str


class AuditDeepReview(TypedDict):
    """One target of a deep-mode round: every clause result was reviewed against the
    originals ("completed"), or the review did not complete and the program results
    stand unreviewed ("degraded"). Either way the file is billed 500."""

    state: Literal["completed", "degraded"]
    reason: NotRequired[Literal["deep_timeout", "deep_review_failed", "deep_review_invalid", "deep_input_missing", "deep_runtime_failed"]]


class DeepClauseReview(TypedDict):
    """The deep reviewer's record for one clause, kept apart from human review.

    amended: accepted original evidence changed without changing the verdict.
    corrected: the finding carries the reviewer's verdict and its checked evidence;
    rejected: the proposed correction failed the evidence check and the program verdict stands.
    """

    decision: Literal["confirmed", "corrected", "amended", "rejected"]
    program_status: Literal["PASS", "NG", "NA", "UNABLE", "ERR"]
    reason: str
    status: NotRequired[Literal["PASS", "NG", "NA", "UNABLE"]]
    proposed_status: NotRequired[Literal["PASS", "NG", "NA", "UNABLE"] | None]
    rejection: NotRequired[str]


class AuditDeepModeOption(TypedDict):
    available: bool
    reason: str | None


class MaterialWire(TypedDict):
    checker_verification: NotRequired[AuditCheckerVerification | None]
    deep_review: NotRequired[AuditDeepReview | None]
    file_id: str
    file_version_id: str
    original_filename: str
    role: MaterialRole
    rule_version_id: str | None
    rule: BoundRule | None
    status: str


class DocumentPair(TypedDict):
    pdf_file_version_id: str
    excel_file_version_id: str


class CaseContext(TypedDict):
    customer_scope: NotRequired[Literal["all"]]
    registration: NotRequired[str]


class Draft(TypedDict):
    task_revision: NotRequired[int]
    id: str
    status: str
    items: list[MaterialWire]
    updated_at: str
    predecessor_id: str | None
    writeback: WritebackTarget
    case_context: NotRequired[CaseContext]
    upload_preparation: NotRequired[AuditUploadPreparation | None]
    preparation_revision: NotRequired[int | None]
    matches: NotRequired[list[DraftRecognition]]
    task_id: NotRequired[str | None]


class DraftRecognition(TypedDict):
    file_version_id: str
    state: Literal["matching", "matched", "unmatched", "reference", "failed"]
    document_type: str | None


class ExcludedTransfer(TypedDict):
    request_id: str
    name: str
    stage: str
    reason: str


class AuditPreparedUpload(TypedDict):
    failure_stage: NotRequired[Literal["selection", "transfer", "receipt", "duplicate"]]
    reason: NotRequired[str]
    request_id: str
    kind: Literal["local", "feishu"]
    name: str
    removed: bool
    byte_size: NotRequired[int]
    content_type: NotRequired[str]
    sha256: NotRequired[str]
    folder: NotRequired[AuditUploadFolder]
    drive_file: NotRequired[AuditUploadDriveFile]


class AuditUploadFolder(TypedDict):
    token: str
    name: str


class AuditUploadDriveFile(TypedDict):
    token: str
    name: str
    type: str


class AuditRecognitionInput(TypedDict):
    file_version_id: str
    validation_id: str | None
    selection: Literal["selected", "unselected", "removed"]
    removal_reason: str | None
    preferred_rule_version_id: NotRequired[str | None]
    replacement_of_file_version_id: NotRequired[str | None]
    reference_only: NotRequired[bool]
    photo: NotRequired[bool]


class AuditUploadPreparation(TypedDict):
    version: Literal[1]
    customer_preference: str | None
    predecessor_id: str | None
    uploads: list[AuditPreparedUpload]
    files: list[AuditRecognitionInput]


class DraftCreateRequest(TypedDict):
    request_id: str
    upload_preparation: AuditUploadPreparation


class WritebackTargetRequest(TypedDict):
    provider: Literal["feishu"]
    object_kind: str
    object_ref: str


class DraftSaveRequest(TypedDict):
    task_revision: NotRequired[int]
    upload_preparation: AuditUploadPreparation
    expected_revision: int
    writeback_target: NotRequired[WritebackTargetRequest | None]


class XlsxCellLocator(TypedDict):
    kind: Literal["xlsx_cell"]
    sheet: str
    cell: str


class XlsxRangeLocator(TypedDict):
    kind: Literal["xlsx_range"]
    sheet: str
    start: str
    end: str


class PdfBlockLocator(TypedDict):
    kind: Literal["pdf_block"]
    page: int
    block: int


class PdfPageLocator(TypedDict):
    kind: Literal["pdf_page"]
    page: int
    region: NotRequired[list[int | float | None]]


class PdfCellLocator(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid")  # type: ignore[misc]

    kind: Literal["pdf_cell"]
    page: Annotated[int, Field(strict=True, ge=1)]
    row: Annotated[int, Field(strict=True, ge=1)]
    column: Annotated[int, Field(strict=True, ge=1)]


class DocxParagraphLocator(TypedDict):
    kind: Literal["docx_paragraph"]
    paragraph: int


class DocxCellLocator(TypedDict):
    kind: Literal["docx_cell"]
    table: int
    row: int
    column: int


class FileVersionLocator(TypedDict):
    kind: Literal["file_version"]
    bytes: NotRequired[str]
    part: NotRequired[Literal["word/document.xml"]]


SemanticLocator = XlsxCellLocator | XlsxRangeLocator | PdfBlockLocator | PdfPageLocator | PdfCellLocator | DocxParagraphLocator | DocxCellLocator | FileVersionLocator


class SemanticSource(TypedDict):
    kind: NotRequired[Literal["structure", "visual"]]
    file_version_id: str
    filename: str
    role: MaterialRole
    locator: SemanticLocator
    excerpt: str


class SemanticScope(TypedDict):
    total: int
    checked: int
    unknown: int


class SemanticDiagnostic(TypedDict):
    code: str
    stage: Literal["conversion", "structure", "visual", "evaluation"]
    severity: Literal["info", "warning", "error"]
    message: str
    blocks_pass: NotRequired[bool]


class SeverityOverride(TypedDict):
    """Checker-assigned level of an NG that differs from the rule default."""

    default: Literal["A", "B", "C"] | None
    level: Literal["A", "B", "C"]
    reason: str


class SemanticEvidence(TypedDict):
    rule_version_id: str
    clause_id: str
    rule_text: str
    sources: list[SemanticSource]
    scope: NotRequired[SemanticScope]
    checks_performed: NotRequired[int]
    assertions_performed: NotRequired[int]
    empty_scope_basis: NotRequired[str]
    diagnostic: NotRequired[str]
    rule_source_file_version_id: NotRequired[str]
    verification_scope: NotRequired[str]
    binding: NotRequired[str]
    evidence_incomplete: NotRequired[bool]
    diagnostics: NotRequired[list[SemanticDiagnostic]]
    severity: NotRequired[Literal["A", "B", "C"]]
    severity_override: NotRequired[SeverityOverride]
    deep_review: NotRequired[DeepClauseReview]


class FindingLocator(TypedDict, total=False):
    suite_revision_id: str
    checker_digest: str
    verification_status: Literal["unverified", "verified"]
    kind: str
    file_id: str
    file_version_id: str
    filename: str
    rule_item_id: str
    semantic: SemanticEvidence


class ReviewCitation(TypedDict):
    file_version_id: str
    location: str
    excerpt: str


class Review(TypedDict):
    judgment: str
    rationale: str
    next_step: str
    version: int
    citations: NotRequired[list[ReviewCitation]]
    # The severity a reviewer gave the item; absent when no reviewer changed it.
    severity: NotRequired[Literal["A", "B", "C"]]


class ReviewVersion(Review):
    reviewed_at: str
    reviewer: str


class ReviewHistory(TypedDict):
    """Every version of one item's human review, newest first."""

    versions: list[ReviewVersion]


class ReviewHint(TypedDict):
    result_attempt: int
    compared_result_attempt: int
    item_key: str
    reason: Literal["same_file_changed", "cross_format_differs"]
    compared_round_id: str
    compared_file_version_id: str
    compared_item_key: str
    clause_id: str
    suite_revision_id: str
    current_status: FindingStatus
    compared_status: FindingStatus
    compared_filename: str


class ReviewDocumentPairs(TypedDict):
    round_id: str
    pairs: list[DocumentPair]


class ReviewHintResponse(TypedDict):
    hint: ReviewHint
    item_key: str
    action: Literal["accepted", "ignored"]


class ReviewHintReceipt(ReviewHintResponse):
    round_id: str
    user_id: str
    recorded_at: str


class ReviewHintCounts(TypedDict):
    accepted: int
    ignored: int
    responded: int
    acceptance_ratio: float | None
    ignore_ratio: float | None


class Finding(TypedDict):
    review_hint: NotRequired[ReviewHint]
    item_key: str
    status: FindingStatus
    item: str
    classification: str
    suggestions: str
    priority: str | None
    locator: FindingLocator | None
    review: Review | None


class RuleCoverageItem(TypedDict):
    id: str
    rule_to_check: str
    coverage: CoverageState
    file_version_id: NotRequired[str]
    rule_version_id: NotRequired[str]
    rule_item_id: NotRequired[str]
    proof_kind: NotRequired[Literal["query", "semantic"]]
    verification_scope: NotRequired[str]
    category: NotRequired[str]
    priority: NotRequired[str | None]
    reason: NotRequired[str]
    item_key: NotRequired[str]
    status: NotRequired[FindingStatus]
    review: NotRequired[Review | None]


class Coverage(TypedDict, total=False):
    checked: list[str]
    unchecked: list[str]
    locator_gap: bool
    rule_items: NotRequired[list[RuleCoverageItem]]
    verification: NotRequired[dict[str, str | int] | None]
    clarifications: NotRequired[list[dict[str, Any]]]


class RoundProgress(TypedDict):
    phase: ProgressPhase
    updated_at: str
    completed_count: NotRequired[int]
    total_count: NotRequired[int]
    stage: NotRequired[Literal["check", "review"]]
    target: NotRequired[str]
    finished: NotRequired[list[str]]


class RoundFailure(TypedDict):
    code: str
    message: str
    retryable: bool


class Round(TypedDict):
    review_document_pairs: NotRequired[list[DocumentPair]]
    id: str
    execution: str
    coverage: Coverage
    predecessor_id: str | None
    source_draft_id: str | None
    result_attempt: int | None
    result_job_id: NotRequired[str | None]
    created_at: str | None
    writeback: WritebackTarget
    case_context: NotRequired[CaseContext]
    progress: RoundProgress | None
    failure: RoundFailure | None
    inputs: list[MaterialWire]
    findings: list[Finding]
    read_view: NotRequired[AuditRoundReadView]
    executor: NotRequired[str]
    executor_revision: NotRequired[str]
    execution_policy: NotRequired[StandardExecutionPolicy]
    deep_mode: NotRequired[bool]


class RoundSummaryRule(TypedDict):
    id: str
    title: str


class ReviewRequest(TypedDict):
    item_key: str
    judgment: str
    rationale: str
    next_step: str
    version: int
    citations: NotRequired[list[ReviewCitation]]
    # Change the item's severity; omitted keeps the one in effect. A change needs a rationale.
    severity: NotRequired[Literal["A", "B", "C"]]


class AuditDurationInterval(TypedDict):
    low: float
    high: float


class AuditDurationEstimate(TypedDict):
    """Seconds one file's standard audit took in this tenant recently: median (low) to 90th percentile (high).

    Null when too few files were measured; the page then shows no estimate.
    """

    per_file_seconds: AuditDurationInterval | None


class QuotaEstimate(TypedDict, total=False):
    remaining_trial_ai_points: int
    estimated_points: int
    target_count: int
    accept_allowed: bool
    accept_reason: str
    quota_sufficient: bool
    enabled: bool
    user_quota: int
    ai_package_purchased: bool
    message: str
    detailed_message: str
    unavailable: bool
    usage_charge_enabled: bool


class DriveFile(TypedDict):
    token: str
    name: str
    type: str
    url: NotRequired[str]


class DriveFilesList(TypedDict):
    files: list[DriveFile]
    next_page_token: NotRequired[str]


class DocLink(TypedDict):
    token: str
    name: str
    doc_type: str
    type: str
    url: str


class DocLinksResponse(TypedDict):
    doc_links: list[DocLink]


class TaskDocumentRequest(TypedDict):
    file_token: str


class TaskDocumentResponse(TypedDict):
    task_id: str


class FeishuFileImportRequest(TypedDict):
    file_token: str
    doc_type: str
    request_id: NotRequired[str]


class PreviewRow(TypedDict):
    number: int
    text: str


class PreviewResponse(TypedDict):
    available: bool
    notice: str
    text: NotRequired[str]
    sheets: NotRequired[list[str]]
    sheet: NotRequired[str]
    start_row: NotRequired[int]
    end_row: NotRequired[int]
    rows: NotRequired[list[PreviewRow]]
    next_row: NotRequired[int | None]


class OfficePreviewResponse(TypedDict):
    available: bool
    notice: NotRequired[str]
    script_url: NotRequired[str]
    config: NotRequired[dict[str, Any]]


class ReportReadOnly(TypedDict):
    # Whether others in the enterprise only read the document and nobody outside sees it (#359). working: being set now;
    # unknown: it could not be read back.
    state: Literal["working", "set", "failed", "unknown"]
    error_code: str | None


class ReportAttachment(TypedDict):
    # One frozen report PDF the document attaches, as its report page names it.
    filename: str
    # The first 12 hex characters of the PDF's SHA-256, as on its report page and at the top of the document.
    fingerprint: str
    state: Literal["working", "attached", "failed", "unknown"]
    error_code: str | None


class ReportExport(TypedDict):
    status: str
    document_id: str | None
    id: NotRequired[str]
    error_code: NotRequired[str | None]
    # Absent on a document delivered before #359.
    read_only: NotRequired[ReportReadOnly]
    attachments: NotRequired[list[ReportAttachment]]
    # The steps its deliverer can retry now (POST .../report/retry).
    retry: NotRequired[list[Literal["read_only", "attachments", "body"]]]
    # A step failed because the person never granted it: signing in again for the report asks for it.
    reauthorize: NotRequired[bool]


class ReportRequest(TypedDict, total=False):
    # The content fingerprint the person saw (from GET); a different current document is refused, not sent.
    if_match: str


class ReportRetryRequest(TypedDict):
    # The person's own delivered document (`report.id`) and the step to retry.
    report_id: str
    step: Literal["read_only", "attachments", "body"]


class ReportEnvelope(TypedDict):
    report: ReportExport | None
    # The document's content, as it would be written now; an approval to send it binds to this.
    content_fingerprint: NotRequired[str]


class IntentOutcome(TypedDict):
    # proposed: not acted on yet; declined: the person said no; otherwise the result of the person's latest attempt.
    state: Literal["proposed", "declined", "pending", "succeeded", "failed", "unknown"]
    reason: NotRequired[str | None]
    # Plan steps the person left unchecked when completing it, with `reason` (#351).
    unselected: NotRequired[list[str]]
    error: NotRequired[str | None]
    at: NotRequired[str]


class OpenIntent(TypedDict):
    """A proposal waiting for the person: completed on `page`, opened with `?intent=<id>`."""

    id: str
    created_at: str
    method: str
    path: str
    page: str


class OpenIntentList(TypedDict):
    intents: list[OpenIntent]


class IntentReceipt(TypedDict):
    """The person's receipt for completing the proposal (#361)."""

    id: str
    number: str


class Intent(TypedDict):
    """A signing action proposed through MCP (#348). The person completes it on `page`, or declines it; which tool asked
    is not shown (#356)."""

    id: str
    tool: str
    created_at: str
    method: str
    path: str
    page: str
    outcome: IntentOutcome
    receipt: NotRequired[IntentReceipt]


class IntentDecline(TypedDict, total=False):
    reason: str


class WritebackResponse(TypedDict, total=False):
    inserted: bool
    round_id: str
    return_url: str


class HostLoginRequest(TypedDict):
    code: str
    redirect_uri: NotRequired[str]


class AuditFileValidation(TypedDict):
    state: Literal["pending", "checking", "valid", "invalid", "error"]
    reasons: list[str]


class FileValidationJob(TypedDict):
    scope: NotRequired[FileValidationScope]
    resume_attempt: NotRequired[int]
    id: str
    source_file_id: str
    source_file_version_id: str
    status: str
    result: AuditFileValidation | JobError | None


class LatestFileValidation(TypedDict):
    validation: FileValidationJob | None


class MatchingCandidate(TypedDict):
    id: str
    title: str


class AuditRuleMatch(TypedDict):
    state: Literal["pending", "matching", "matched", "reference", "unmatched", "failed"]
    metadata: Metadata
    document_type: str | None
    rule: BoundRule | None
    gaps: list[str]
    candidates: NotRequired[list[MatchingCandidate]]


class AuditProgress(TypedDict):
    completed: int
    total: int


class AuditCompletionEstimate(TypedDict):
    """Service estimate of task completion, including initial reports under D3.

    Times are timezone-qualified RFC 3339; observed_at <= earliest_at <= latest_at.
    This interval is not a progress counter or a client-side countdown.
    """

    observed_at: str
    earliest_at: str
    latest_at: str


class AuditEvidenceReference(TypedDict):
    file_version_id: str
    locator: SemanticLocator | None
    # The locator in the one wording people read; absent exactly when the locator is.
    label: str | None
    excerpt: str
    location_gap: str | None
    rendition: Literal["original", "derived"]
    derived_file_version_id: str | None


class AuditDiagnosticAction(TypedDict):
    """An evidenced next step, not a new verdict or an edit inferred from the first source."""

    point_id: str
    kind: str
    action_kind: Literal["complete_field", "verify", "blocked", "supply", "reread", "clarify", "review"]
    problem: str
    fix: str
    instruction: str
    sources: list[AuditEvidenceReference]
    obligation_key: NotRequired[list[str]]
    missing_document: NotRequired[str]
    part_number: NotRequired[str]
    dependency_resolved: NotRequired[bool]
    dependency_clause_id: NotRequired[str]
    dependency_point_id: NotRequired[str]
    dependency_file_version_id: NotRequired[str]


class AuditClauseEvaluation(TypedDict):
    rule_item: RuleItem
    execution: Literal["queued", "running", "completed", "failed"]
    coverage: CoverageState
    finding: Finding | None
    scope: SemanticScope | None
    scope_notice: str | None
    evidence: list[AuditEvidenceReference]
    diagnostic_actions: NotRequired[list[AuditDiagnosticAction]]
    verification_scope: NotRequired[str | None]
    review_item_key: NotRequired[str]
    review: NotRequired[Review | None]
    # The clause's standing, defined once by the server: the machine result, or the result
    # recomputed from confirmed original facts; and whether it still needs a person.
    outcome: NotRequired[Literal["PASS", "NG", "NA", "UNABLE", "ERR", "uncovered", "running"]]
    attention: NotRequired[bool]
    objected: NotRequired[bool]
    confirmation: NotRequired["AuditFactConfirmation"]


class AuditTaskSource(TypedDict):
    kind: Literal["meego_work_item"]
    url: str


class AuditFactConfirmation(TypedDict):
    """A clause the machine could not decide, settled by recomputation from confirmed original facts."""

    status: Literal["PASS", "NG", "NA", "UNABLE", "ERR"]
    suggestions: str
    confirmed_by: list[str]
    confirmed_at: str
    sources: list[dict[str, Any]]


class AuditResultCounts(TypedDict):
    """Terminal checks only: failed/ERR, uncovered, unknown, then verified PASS/NG.

    Categories are exclusive; queued/running checks do not add counts.
    Older saved projections can omit the verified NA count.
    """

    pass_count: int
    ng_count: int
    na_count: NotRequired[int]
    unknown_count: int
    not_covered_count: int
    error_count: int


class AuditReportReference(TypedDict):
    """One file's frozen report. Stored ZIP and share requests keep exactly these five keys."""

    task_id: str
    round_id: str
    file_version_id: str
    result_attempt: int
    report_id: str


class AuditPackageReportReference(TypedDict):
    """The round's whole-package report (#385): one per round and result attempt, no file version."""

    task_id: str
    round_id: str
    result_attempt: int
    report_id: str
    scope: Literal["package"]


# A report reference anywhere references are listed: a file's report or the round's package report.
AuditAnyReportReference = AuditReportReference | AuditPackageReportReference


class AuditReportArtifact(TypedDict):
    artifact_id: str
    filename: str
    content_type: Literal["application/pdf", "application/zip"]
    byte_size: int


class AuditReportPackageRequest(TypedDict):
    request_id: str
    reports: list[AuditAnyReportReference]


class AuditReportPackageRetryRequest(TypedDict):
    request_id: str
    package_id: str
    expected_attempt: int


class AuditReportRegenerationRequest(TypedDict):
    request_id: str
    reference: AuditAnyReportReference


class AuditPackageReportRequest(TypedDict):
    """Generate an ended round's missing package report once (#385); free, and the round's results do not change."""

    round_id: str
    result_attempt: int


class AuditFileReport(TypedDict):
    state: Literal["not_eligible", "pending", "generating", "ready", "failed"]
    report_id: str | None
    reason: str | None
    generated_at: NotRequired[str | None]
    artifact: NotRequired[AuditReportArtifact | None]
    # The first 12 hex characters of the PDF's SHA-256: a Feishu report document names the same (#359).
    fingerprint: NotRequired[str | None]
    regenerate_allowed: NotRequired[bool]
    regenerate_reason: NotRequired[str | None]
    generation_request: NotRequired[AuditAcceptance | None]


class AuditPackageReport(AuditFileReport):
    """The round's whole-package report (#385), frozen like a file's report.

    ``reference`` names it once it exists. ``conclusion`` is the package's own: NG with supplier fixes, UNKNOWN with
    only items for people to check, PASS with neither, INCOMPLETE when the round failed. ``backfill_allowed`` marks an
    ended round from before package reports, for any reader to have it generated once.
    """

    reference: AuditPackageReportReference | None
    conclusion: Literal["PASS", "NG", "UNKNOWN", "INCOMPLETE"] | None
    # The round's current result attempt, which a backfill request names; None before the round has ended.
    result_attempt: NotRequired[int | None]
    backfill_allowed: NotRequired[bool]


class AuditFileReview(TypedDict):
    checker_verification: NotRequired[AuditCheckerVerification | None]
    round_id: str
    file_version_id: str
    result_attempt: int | None
    rule: BoundRule
    execution: Literal["queued", "running", "completed", "review_failed"]
    progress: AuditProgress
    failure: RoundFailure | None
    conclusion: Literal["PASS", "NG", "UNKNOWN"] | None
    # The machine conclusion with clauses settled by confirmed original facts; reports keep the machine one.
    confirmed_conclusion: NotRequired[Literal["PASS", "NG", "UNKNOWN"] | None]
    counts: AuditResultCounts
    checks: list[AuditClauseEvaluation]
    unmapped_findings: NotRequired[list[Finding]]
    report: AuditFileReport


class AuditRoundReadFile(TypedDict):
    file: FileVersion
    role: MaterialRole
    rule: BoundRule | None
    audit: AuditFileReview | None


class AuditRoundReadView(TypedDict):
    files: list[AuditRoundReadFile]
    unassigned_findings: list[Finding]


class AuditAcceptance(TypedDict):
    request_id: str
    state: Literal["pending", "accepted", "rejected"]
    reason: str | None


class AuditReportUpdate(TypedDict):
    reference: AuditAnyReportReference
    receipt: AuditAcceptance
    report: AuditFileReport | None


class AuditReportPackageOutcome(TypedDict):
    """Preparation of one frozen report, not a downloadable partial package."""

    reference: AuditAnyReportReference
    state: Literal["pending", "prepared", "failed"]
    reason: str | None
    filename: NotRequired[str]
    checker_verification: NotRequired[AuditCheckerVerification | None]


class AuditReportPackage(TypedDict):
    """One recoverable packaging job; report references are fixed at creation."""

    package_id: str | None
    attempt: NotRequired[int]
    reports: list[AuditAnyReportReference]
    outcomes: NotRequired[list[AuditReportPackageOutcome]]
    receipt: AuditAcceptance
    state: Literal["pending", "generating", "ready", "failed"]
    artifact: AuditReportArtifact | None
    reason: str | None
    retry_allowed: bool


class AuditFileDisplayValues(TypedDict):
    """Complete display snapshot; null clears a value, part is the part name.

    Receipts saved before ``project`` existed have no such key.
    """

    customer: str | None
    model: str | None
    project: NotRequired[str | None]
    part_number: str | None
    part: str | None


class AuditFileDisplayInfo(TypedDict):
    """Revisioned display correction, never a replacement for frozen metadata."""

    revision: int
    values: AuditFileDisplayValues


class AuditFileDisplayReference(TypedDict):
    task_id: str
    round_id: str
    file_version_id: str


class AuditFileDisplayRequest(TypedDict):
    """Canonical UUID identities keep the original request and receipt identical."""

    request_id: str
    reference: AuditFileDisplayReference
    expected_revision: int
    values: AuditFileDisplayValues


class AuditFileDisplayReceipt(TypedDict):
    """Only rejected/conflict prove no write; unknown retains the request.

    A saved receipt contains that request's next revision, not the latest Task.
    A conflict contains the current display snapshot for explicit reconciliation.
    No receipt grants current editing permission.
    """

    request: AuditFileDisplayRequest
    state: Literal["pending", "saved", "rejected", "conflict", "unknown"]
    info: AuditFileDisplayInfo | None
    reason: str | None


class AuditRecognitionFile(TypedDict):
    file: FileVersion
    selection: Literal["selected", "unselected", "removed"]
    removal_reason: str | None
    validation: AuditFileValidation
    validation_id: NotRequired[str]
    match: AuditRuleMatch | None
    preferred_rule_version_id: NotRequired[str]
    replacement_of_file_version_id: NotRequired[str]
    reference_only: NotRequired[bool]
    rule_options: NotRequired[list[MatchingCandidate]]


class AuditTaskFile(AuditRecognitionFile):
    # While the round runs: this file's place in it.
    run_state: NotRequired[Literal["pending", "prepared", "processing", "done"]]
    deep_review: NotRequired[AuditDeepReview | None]
    validation_scope: NotRequired[FileValidationScope]
    audit: NotRequired[AuditFileReview | None]
    display_info: NotRequired[AuditFileDisplayInfo | None]


class FeishuJsapiConfig(TypedDict):
    """Arguments for window.h5sdk.config on the signed page; valid for about 10 minutes."""

    app_id: str
    timestamp: int
    nonce_str: str
    signature: str


class AuditShareTargetReference(TypedDict):
    id: str
    kind: Literal["user", "group"]


class AuditShareTarget(AuditShareTargetReference):
    display_name: str
    organization_id: str
    eligibility: Literal["eligible", "blocked", "unknown"]
    reason: str | None


class AuditShareTargetsPage(TypedDict):
    organization_id: str
    organization_name: str
    targets: list[AuditShareTarget]
    next_page_token: str | None


class AuditShareContent(TypedDict):
    kind: Literal["link", "pdf", "zip"]
    artifact: AuditReportArtifact | None
    package_id: str | None


class AuditReportShareRequest(TypedDict):
    request_id: str
    organization_id: str
    reports: list[AuditAnyReportReference]
    targets: list[AuditShareTargetReference]
    content: AuditShareContent


class AuditShareAttemptReference(TypedDict):
    target: AuditShareTargetReference
    attempt_id: str


class AuditShareReadRequest(TypedDict):
    """Read specific attempts; a missing transport reply is not a retry permit."""

    request_id: str
    attempts: list[AuditShareAttemptReference]


class AuditShareDelivery(TypedDict):
    target: AuditShareTarget
    attempt_id: str
    state: Literal["pending", "sent", "failed", "unknown"]
    reason: str | None
    retry_allowed: bool


class AuditReportShare(TypedDict):
    """Current recoverable send operation, not a user-facing share history."""

    request: AuditReportShareRequest
    receipt: AuditAcceptance
    deliveries: list[AuditShareDelivery]


class AuditReportShareRetry(TypedDict):
    target: AuditShareTargetReference
    attempt_id: str


class AuditSharedReport(TypedDict):
    checker_verification: NotRequired[AuditCheckerVerification | None]
    name: str
    # A file's conclusion, or the package report's (UNKNOWN, INCOMPLETE possible); the package has no rule.
    conclusion: Literal["PASS", "NG", "UNKNOWN", "INCOMPLETE"]
    rule: RoundSummaryRule | None
    reference: AuditAnyReportReference
    report: AuditFileReport


class AuditSharedReports(TypedDict):
    reports: list[AuditSharedReport]
    archive: AuditReportArtifact | None


class RelatedAuditTask(TypedDict):
    id: str
    number: str


class AuditTaskCreator(TypedDict):
    """Everyone in the enterprise sees a task; only its creator (mine) changes it."""

    name: str
    mine: bool


class AuditTaskIdentity(TypedDict):
    id: str
    number: str
    state: Literal["matching", "pending_confirm", "reviewing", "completed"]
    created_at: str
    updated_at: str
    creator: AuditTaskCreator
    source_draft_id: str | None
    round_id: str | None
    # The chosen rule set's key; None only on tasks from before every task named one (they are re-recognized under a chosen one).
    customer_preference: str | None
    completion_reason: Literal["no_matching_rules", "processed", "replaced"] | None
    estimated_points: int | None
    input_revision: NotRequired[int]
    recognition_request_id: NotRequired[str]
    predecessor_id: NotRequired[str]
    predecessor_task_id: NotRequired[str]
    successor_tasks: NotRequired[list[RelatedAuditTask]]


class AuditRecognitionRequest(TypedDict):
    expected_upload_revision: NotRequired[int]
    added_uploads: NotRequired[list[AuditPreparedUpload]]
    request_id: str
    # The registered customer key whose rule set the task uses; a task without one is refused with customer_required.
    customer_preference: str
    files: list[AuditRecognitionInput]
    task_id: NotRequired[str]
    expected_revision: NotRequired[int]
    predecessor_id: NotRequired[str]
    source_draft_id: NotRequired[str]
    expected_draft_revision: NotRequired[int]
    # Where the finished audit writes back; fixed with the task's first inputs.
    writeback_target: NotRequired[WritebackTargetRequest]


class AuditReauditFile(AuditRecognitionFile):
    # The Feishu document this file was imported from, so the Docs Add-on can tell which link it is.
    feishu_file_token: NotRequired[str]


class AuditReauditSource(TypedDict):
    kind: Literal["meego_work_item"]


class AuditReauditInputs(TypedDict):
    predecessor_id: str
    customer_preference: str | None
    source: NotRequired[AuditReauditSource]
    files: list[AuditReauditFile]


class AuditRecognitionRead(TypedDict):
    request_id: str
    task_id: str
    state: Literal["accepted", "unknown"]
    input_revision: int | None
    task: AuditTask | None


class AuditTaskEndRequest(TypedDict):
    expected_upload_revision: NotRequired[int]
    unselected_file_version_ids: NotRequired[list[str]]
    expected_revision: int
    removals: NotRequired[list[AuditTaskRemoval]]


class AuditTaskConfirmRequest(TypedDict):
    request_id: str
    expected_revision: int
    expected_confirmation_basis_digest: str


class AuditTaskRemoval(TypedDict):
    file_version_id: str
    removal_reason: str


class AuditRecognitionTasks(TypedDict):
    tasks: list[AuditTaskSummary]
    next_offset: int | None


class AuditTaskSummaryFile(TypedDict):
    file: FileVersion
    selection: Literal["selected", "unselected", "removed"]


class AuditTaskSubject(TypedDict):
    customer: str | None
    model: str | None
    part: str | None


class AuditTaskSummary(TypedDict):
    id: str
    number: str
    state: Literal["matching", "pending_confirm", "reviewing", "completed"]
    input_revision: int
    created_at: str
    updated_at: str
    creator: AuditTaskCreator
    round_id: str | None
    completion_reason: Literal["no_matching_rules", "processed", "replaced"] | None
    deep_mode: bool
    files: list[AuditTaskSummaryFile]
    subject: NotRequired[AuditTaskSubject]
    execution: NotRequired[Literal["queued", "running", "completed", "failed"]]
    has_execution_error: NotRequired[bool]
    result_counts: NotRequired[dict[str, int]]
    reviewed_count: NotRequired[int]
    uncovered_count: NotRequired[int]


class AuditNotificationDelivery(TypedDict):
    state: Literal["not_due", "queued", "preparing", "sending", "unknown", "sent", "failed", "suppressed"]
    reason: str | None


class AuditNotificationPreference(TypedDict):
    task_id: str
    enabled: bool
    revision: int
    can_change: bool
    available: bool
    delivery: AuditNotificationDelivery


class AuditNotificationPreferenceRequest(TypedDict):
    enabled: bool
    expected_revision: int


class AuditTaskDeepModeRequest(TypedDict):
    deep_mode: bool
    expected_revision: int


class AuditTaskConfirmationExclusion(TypedDict):
    file_version_id: str
    reason: str


class AuditTaskConfirmationScope(TypedDict):
    capacity_error: NotRequired[str]
    target_file_version_ids: list[str]
    reference_file_version_ids: list[str]
    excluded_files: list[AuditTaskConfirmationExclusion]


class AuditRun(TypedDict):
    """The task under way while a round runs: preparing or auditing one file, or summarizing the results."""

    stage: Literal["prepare", "audit", "summary"]
    file_version_id: NotRequired[str]
    index: NotRequired[int]
    total: NotRequired[int]


class AuditTask(AuditTaskIdentity):
    """Persisted Task/Round view; optional delivery operations need their own API."""

    pending_upload_revision: NotRequired[int]
    excluded_transfers: NotRequired[list[ExcludedTransfer]]
    confirmation_basis_digest: str | None
    confirmation_scope: AuditTaskConfirmationScope | None
    deep_mode: bool
    deep_mode_option: NotRequired[AuditDeepModeOption]
    files: list[AuditTaskFile]
    execution: NotRequired[Literal["queued", "running", "completed", "failed"]]
    has_execution_error: NotRequired[bool]
    # Where the task came from, as a way back (a Feishu Project work item).
    source: NotRequired["AuditTaskSource"]
    # The round's standing, defined once; every page reads it.
    conclusion: NotRequired[Literal["PASS", "NG", "UNKNOWN", "ERROR"] | None]
    machine_conclusion: NotRequired[Literal["PASS", "NG", "UNKNOWN", "ERROR"] | None]
    objection: NotRequired[bool]
    # Present once the task has a round: whether this person reviews it and confirms its original facts. The round's
    # creator does; a round started from a Feishu Project work item is reviewed by the enterprise's own people instead.
    can_review: NotRequired[bool]
    acceptance: NotRequired[AuditAcceptance]
    progress: NotRequired[AuditProgress]
    run: NotRequired["AuditRun"]
    completion_estimate: NotRequired[AuditCompletionEstimate | None]
    round_started_at: NotRequired[str | None]
    notification_enabled: NotRequired[bool]
    notification_revision: NotRequired[int]
    usage_notice: NotRequired[str | None]
    # The ZIP of selected reports. Not the package report below.
    report_package: NotRequired[AuditReportPackage | None]
    report_share: NotRequired[AuditReportShare | None]
    # The round's whole-package report (#385); absent before the task has a round.
    package_report: NotRequired[AuditPackageReport | None]


class AuditResultReference(TypedDict):
    task_id: str
    round_id: str
    file_version_id: str
    result_attempt: int | None


class AuditHistoryEntry(TypedDict):
    document_id: str
    reference: AuditResultReference
    sequence: int
    audited_at: str
    initiator: str
    execution: Literal["queued", "running", "completed", "review_failed"]
    conclusion: Literal["PASS", "NG", "UNKNOWN"] | None
    rule_title: str | None
    source_revision: str | None
    report: AuditFileReport


class AuditArchiveDocument(TypedDict):
    """Opaque product identity mapped to a confirmed provider document, not file_id."""

    document_id: str
    provider: Literal["feishu"]
    title: str
    metadata: Metadata
    document_type: str | None
    updated_at: str
    latest_completed: AuditHistoryEntry | None
    latest_activity: AuditHistoryEntry | None


class AuditArchiveCategory(TypedDict):
    id: str
    label: str
    count: int
    parts: list[AuditArchivePart]


class AuditArchivePart(TypedDict):
    id: str
    label: str
    count: int


class AuditArchiveCustomer(TypedDict):
    """The documents whose files write one customer, as the same vehicle/part tree; filter by `customer` = `name` plus a category id.

    `name` is the customer value exactly as the files recorded it; it is never matched to a rule set or renamed.
    """

    name: str
    count: int
    categories: list[AuditArchiveCategory]


class AuditArchiveQuery(TypedDict):
    search: str
    category_id: str | None
    document_type: str | None
    customer: str | None
    initiator: str | None
    from_date: str | None
    through_date: str | None
    result: Literal["PASS", "NG", "UNKNOWN", "none", "active"] | None
    page: int
    page_size: Literal[10]


class AuditArchivePage(TypedDict):
    query: AuditArchiveQuery
    documents: list[AuditArchiveDocument]
    total: int
    document_count: int
    categories: list[AuditArchiveCategory]
    customer_groups: list[AuditArchiveCustomer]
    document_types: list[str]
    initiators: list[str]


class AuditHistoryPage(TypedDict):
    document: AuditArchiveDocument
    entries: list[AuditHistoryEntry]
    default_reference: AuditResultReference | None


class AuditArchiveOriginal(TypedDict):
    file_version_id: str
    file: FileVersion | None


class AuditHistoryDetail(TypedDict):
    """One frozen result of a task, readable by the whole enterprise; creator.mine says who may change it, can_review who reviews it.

    report_share, when present, belongs to this single full report reference.
    Do not inherit the source task's latest, unrelated share operation.
    """

    entry: AuditHistoryEntry
    creator: AuditTaskCreator
    can_review: bool
    file: AuditTaskFile
    frozen_file_version_ids: list[str]
    originals: list[AuditArchiveOriginal]
    report_share: NotRequired[AuditReportShare | None]


class AuditUploadItem(TypedDict):
    """A request receipt, not proof of parsing or a task before matching.

    retry_allowed requires a terminal failure with no previous write in flight.
    Unknown/non-ready observation alone never permits another upload.
    """

    request_id: str
    state: Literal["uploading", "ready", "failed", "unknown"]
    file: FileVersion | None
    reason: str | None
    retry_allowed: bool
    resume_allowed: NotRequired[bool]


class AuditUsageQuery(TypedDict):
    range: Literal["7d", "30d", "90d", "all"]
    search: str
    settlement: Literal["", "charged", "pending", "processing", "unknown", "trial"]
    page: int
    page_size: Literal[10]


class AuditUsageMetric(TypedDict):
    value: int | None
    reason: str | None


class AuditUsageSummary(TypedDict):
    """Acceptance-month totals; settlement never moves the original obligation."""

    month: str
    timezone: str
    as_of: str
    consumption_count: AuditUsageMetric
    previous_consumption_count: AuditUsageMetric
    charged_points: AuditUsageMetric
    pending_points: AuditUsageMetric
    free_remaining: AuditUsageMetric
    free_total: AuditUsageMetric


class AuditUsageOrder(TypedDict):
    """Verified debit order and actual debit time, never a usage-report ACK."""

    order_id: str
    confirmed_at: str


class AuditUsageAllocation(TypedDict):
    free_points: int | None
    paid_points: int | None
    reason: str | None


class AuditUsageSettlement(TypedDict):
    state: Literal["charged", "pending", "processing", "unknown", "trial"]
    reason: str | None


class AuditUsageEntry(TypedDict):
    """One stable file-audit obligation, not a free/paid pool slice or attempt."""

    usage_id: str
    occurred_at: str
    debited_at: str | None
    filename: str
    audit_sequence: int | None
    initiator: str
    points: Literal[500]
    allocation: AuditUsageAllocation
    orders: list[AuditUsageOrder]
    order_reason: str | None
    settlement: AuditUsageSettlement
    reference: AuditResultReference
    document_id: str | None


class OpsUsageState(TypedDict):
    count: int
    points: int


class OpsUsageStates(TypedDict):
    charged: OpsUsageState
    pending: OpsUsageState
    processing: OpsUsageState
    unknown: OpsUsageState
    trial: OpsUsageState


class OpsUsageChannels(TypedDict):
    """Points by entrance: a round a Feishu Project submission was accepted as, or any other; they add up to points."""

    meego: int
    other: int


class OpsFreeQuota(TypedDict):
    total: int
    used: int


class OpsLegacyUsage(TypedDict):
    """Legacy paid records (None while legacy cannot be read) and the legacy trial points counted as used free points."""

    paid_count: int | None
    paid_points: int | None
    trial_points: int


class OpsTenantUsage(TypedDict):
    """One enterprise over all history, each figure as its own usage page states it (#390)."""

    tenant_key: str
    name: str | None
    # For an enterprise without a name: a space it pays for, or someone who signed in, to tell it apart.
    hint: str | None
    current: bool
    file_count: int
    points: int
    states: OpsUsageStates
    unattributed_points: int
    channels: OpsUsageChannels
    free: OpsFreeQuota | None
    legacy: OpsLegacyUsage


class OpsTenantRow(OpsTenantUsage):
    settings: OpsTenantSettingsSummary


class OpsTenantSettingsSummary(TypedDict):
    """What is set for one enterprise: admitted or not, its own free points, its own model, how many spaces it serves."""

    admitted: bool
    quota_points: int | None
    own_model: bool
    spaces: int


class OpsAccessRequest(TypedDict):
    """An enterprise whose Feishu sign-in was refused and that is still not admitted; never who tried."""

    tenant_key: str
    name: str | None
    attempts: int
    last_at: str


class OpsLegacyAvailability(TypedDict):
    available: bool
    unassigned_count: int | None


class OpsUsageOverview(TypedDict):
    as_of: str
    timezone: str
    legacy: OpsLegacyAvailability
    tenants: list[OpsTenantRow]
    access_requests: list[OpsAccessRequest]


class OpsInitiatorUsage(TypedDict):
    name: str
    file_count: int
    points: int
    states: OpsUsageStates


class OpsUsageFile(TypedDict):
    usage_id: str
    occurred_at: str
    debited_at: str | None
    filename: str
    audit_sequence: int | None
    initiator: str
    points: Literal[500]
    allocation: AuditUsageAllocation
    orders: list[AuditUsageOrder]
    order_reason: str | None
    settlement: AuditUsageSettlement
    channel: Literal["meego", "other"]


class OpsLegacyRecord(TypedDict):
    occurred_at: str | None
    points: int | None


class OpsTenantUsageDetail(TypedDict):
    as_of: str
    timezone: str
    tenant: OpsTenantUsage
    initiators: list[OpsInitiatorUsage]
    files: list[OpsUsageFile]
    legacy_records: list[OpsLegacyRecord] | None


class OpsRunningItem(TypedDict):
    """One piece of accepted work still queued or running (#420): an audit with its own model jobs, or another model job."""

    id: str
    kind: Literal["audit", "file_validation", "file_analysis", "other"]
    tenant_key: str
    name: str | None
    state: Literal["queued", "running"]
    deep_mode: bool
    accepted_at: str
    initiator: str
    # The entrance of an audit: accepted as a Feishu Project submission, or any other; None for other work.
    channel: Literal["meego", "other"] | None
    files: list[str]
    # Whether the enterprise is on record here (it has an enterprise page); work of one this version does not know is
    # still listed, by its internal identifier.
    known: bool
    # What tells apart an enterprise without a Feishu name, as on the other back-office pages.
    hint: str | None


class OpsRunning(TypedDict):
    as_of: str
    timezone: str
    items: list[OpsRunningItem]


class OpsModelUses(TypedDict):
    text: str
    vision: str
    coding: str


class OpsTenantModelSetting(TypedDict):
    """An enterprise's own model as recorded: endpoint, each use's model and reasoning effort ('' when none is set), and
    the key's fingerprint ('' when it was set before fingerprints were kept). Never the key."""

    base_url: str
    models: OpsModelUses
    efforts: OpsModelUses
    fingerprint: str


class OpsTenantModel(OpsTenantModelSetting):
    tenant_key: str
    name: str | None
    # The setting's version: a change names it and is refused when another change came first.
    revision: str
    updated_by: str
    updated_at: str


class OpsTenantModelChange(TypedDict):
    id: int
    tenant_key: str
    name: str | None
    action: Literal["created", "changed", "deleted"]
    before: OpsTenantModelSetting | None
    after: OpsTenantModelSetting | None
    author: str
    created_at: str


class OpsTenant(TypedDict):
    tenant_key: str
    name: str | None


class OpsTenantModels(TypedDict):
    """Enterprises' own models (#421): every enterprise this version knows, those with their own model, latest changes first."""

    timezone: str
    tenants: list[OpsTenant]
    models: list[OpsTenantModel]
    changes: list[OpsTenantModelChange]
    # What tells apart each enterprise without a name, by key.
    hints: dict[str, str]


class OpsModelCheckItem(TypedDict):
    # text, structured (structured output), vision, coding (Deep).
    use: Literal["text", "structured", "vision", "coding"]
    ok: bool
    # Why it failed: timeout; provider_status (the model service refused, with its HTTP status only); invalid_output
    # (an answer that is not what was asked); request_failed (no answer: not reachable); unconfigured (nothing usable set).
    reason: Literal["timeout", "provider_status", "invalid_output", "request_failed", "unconfigured"] | None
    status: int | None


class OpsModelCheck(TypedDict):
    """One check of saved model settings, answered to whoever asked and never stored."""

    # What was checked: the configuration revision (platform) or the enterprise's setting version, and when it was saved.
    revision: str
    updated_at: str
    checked_at: str
    items: list[OpsModelCheckItem]


class OpsTenantModelSaved(TypedDict):
    model: OpsTenantModel | None


class OpsConfigChange(TypedDict):
    name: str
    secret: bool
    before: str | None
    after: str | None


class OpsConfigRevision(TypedDict):
    """One stored revision: who made it (imported first), when, and what it changed. Secrets appear as fingerprints."""

    id: int
    created_at: str
    author: str
    imported: bool
    # Written by the release that moved the admission list into the back office.
    migrated: bool
    reverted_to: int | None
    changes: list[OpsConfigChange]


class OpsConfigItem(TypedDict):
    """A configuration the back office holds. A secret shows only whether it is set and its fingerprint, never a value."""

    name: str
    label: str
    group: str
    kind: Literal["text", "bool", "int", "json", "url", "list", "effort", "operators", "tenants", "people"]
    secret: bool
    execution: bool
    set: bool
    value: str | None
    fingerprint: str | None
    # What the services use while it is unset; none for a secret or an item without one.
    default: str | None


class OpsConfigBootstrap(TypedDict):
    """Kept in the deployment: only its name and where it is."""

    name: str
    location: str


class OpsConfigInstance(TypedDict):
    pod: str
    container: str
    revision: int
    failure: str | None
    started_at: str
    reported_at: str
    reporting: bool


class OpsIntake(TypedDict):
    paused: bool
    unfinished: int


class OpsMeegoPlugin(TypedDict):
    """A Feishu Project plugin PPAP serves: its ID, and fingerprints of its secret and event token."""

    plugin_id: str
    default: bool
    secret_fingerprint: str | None
    event_token_fingerprint: str | None


class OpsConfig(TypedDict):
    revision: OpsConfigRevision | None
    items: list[OpsConfigItem]
    plugins: list[OpsMeegoPlugin]
    bootstrap: list[OpsConfigBootstrap]
    instances: list[OpsConfigInstance]
    intake: OpsIntake
    # Until when this sign-in may change configuration; after it the person signs in again.
    may_change_until: str | None


class OpsPerson(TypedDict):
    identity: str
    name: str
    enterprise: str | None
    # Without an enterprise name: who signed in from it or a space it pays for, to tell it apart.
    enterprise_hint: str | None
    fallback: bool
    # Whether the person's enterprise is open now: an operator's must be; anyone else's only so they can get in.
    admitted: bool


class OpsOperators(TypedDict):
    revision: int | None
    operators: list[OpsPerson]
    reviewers: list[OpsPerson]


class OpsCandidates(TypedDict):
    people: list[OpsPerson]


class OpsConfigSaved(TypedDict):
    revision: OpsConfigRevision


class OpsUnfinished(TypedDict):
    """What closing an enterprise would end."""

    work: int
    submissions: int
    writebacks: int
    notifications: int


class OpsTenantSettings(OpsTenantSettingsSummary):
    tenant_key: str
    name: str | None
    # Without a name: who signed in from it or a space it pays for, to tell it apart.
    hint: str | None
    # Names of the Feishu Project spaces it pays for now, for telling it apart when it has no name.
    space_names: list[str]
    revision: int | None
    shared_quota_points: int
    # Free points used so far; null when the usage item is not set.
    free_used: int | None
    # An operator signs in through this enterprise: it cannot be closed.
    operators_enterprise: bool
    unfinished: OpsUnfinished


class OpsFeishuPerson(TypedDict):
    """Someone who signed in to PPAP with Feishu for this enterprise; channels among web, docs and mcp."""

    name: str | None
    first_at: str | None
    last_at: str | None
    channels: list[Literal["web", "docs", "mcp"]]


class OpsSpace(TypedDict):
    plugin_id: str
    project_key: str
    project_name: str | None
    meego_tenant_key: str
    meego_tenant_name: str | None
    # Empty: any type, chosen in the plugin by the space's administrators.
    work_item_type_keys: list[str]
    # The limited types' names as Feishu Project gave them at registration, by key.
    work_item_type_names: dict[str, str]
    state: Literal["active", "disabled", "uninstalled"]
    enabled_at: str | None
    disabled_at: str | None


class OpsMeegoMember(TypedDict):
    name: str | None
    first_at: str | None
    last_at: str | None
    meego_tenant_name: str | None


class OpsTenantEntries(TypedDict):
    feishu: list[OpsFeishuPerson]
    spaces: list[OpsSpace]
    members: list[OpsMeegoMember]


class OpsSpaceOfTenant(OpsSpace):
    tenant_key: str
    tenant_name: str | None


class OpsSpaces(TypedDict):
    spaces: list[OpsSpaceOfTenant]
    # What tells apart each enterprise without a name, by key.
    hints: dict[str, str]


class OpsWorkItemType(TypedDict):
    key: str
    name: str


class OpsSpaceCandidate(TypedDict):
    """A space the plugin is installed in that PPAP does not serve yet."""

    plugin_id: str
    project_key: str
    project_name: str | None
    meego_tenant_key: str
    meego_tenant_name: str | None
    # An administrator of the space Feishu Project confirms; without one the space cannot be registered yet.
    admin_found: bool
    types: list[OpsWorkItemType]
    # Approvals left from an earlier registration; registering again is refused.
    prior_approvals: bool


class OpsSpaceCandidates(TypedDict):
    spaces: list[OpsSpaceCandidate]
    # Feishu Project tenants whose installation could not be read now.
    unreadable_tenants: int


class OpsSpaceSaved(TypedDict, total=False):
    registered: bool
    disabled: bool


class OpsChangeItem(TypedDict, total=False):
    """One thing a configuration revision changed, in business terms."""

    type: Literal["admission", "quota", "people", "secret", "value", "plugin"]
    # A plugin's change: its secret's or event token's fingerprint, or whether it is the default plugin.
    plugin_id: str
    part: Literal["default", "secret", "event_token"]
    opened: list[str]
    closed: list[str]
    tenant_key: str
    list: Literal["operators", "reviewers"]
    added: list[str]
    removed: list[str]
    name: str
    label: str
    group: str
    kind: str
    before: Any
    after: Any


class OpsChange(TypedDict, total=False):
    """One entry of the timeline: a configuration revision, a space registration change, or an enterprise's own model."""

    kind: Literal["config", "space", "model"]
    id: str
    created_at: str
    author: str | None
    revision: int
    imported: bool
    migrated: bool
    reverted_to: int | None
    items: list[OpsChangeItem]
    action: str
    tenant_key: str
    project_name: str | None
    meego_tenant_name: str | None
    # Registrations only: the types registered, empty for any type, and their names by key.
    work_item_type_keys: list[str] | None
    work_item_type_names: dict[str, str] | None
    before: Any
    after: Any


class OpsChanges(TypedDict):
    entries: list[OpsChange]
    tenants: dict[str, str | None]
    # For an enterprise without a name, something to tell it apart by.
    hints: dict[str, str]
    people: dict[str, OpsPerson]


class AuditUsagePage(TypedDict):
    """Read-only projection; date windows use summary.timezone, not browser time."""

    organization_id: str
    organization_name: str
    query: AuditUsageQuery
    summary: AuditUsageSummary
    entries: list[AuditUsageEntry]
    total: int
    from_date: str | None
    through_date: str
    notices: list[Literal["ai_disabled", "no_package", "paid_insufficient"]]
    unattributed: NotRequired[AuditUsageUnattributed]


class AuditUsageUnattributed(TypedDict):
    slice_count: int
    points: int
    reason: str | None


class CustomerTypeEntry(TypedDict):
    """One document type of a customer's type set M: its PPAP code and the type name rules use; `type_names` names it."""

    code: str
    rule_type: str


class CustomerCoverage(TypedDict):
    """M and its two independent numerators: types with a controlled template, and types with a current rule (each type once)."""

    version: str
    effective_from: str
    types: list[CustomerTypeEntry]
    template_types: list[str]
    rule_types: list[str]


class AuditCustomer(TypedDict):
    """A registered customer. `name` is the only name shown; `key` is what rules carry and a customer preference submits, never shown.

    Null coverage means M is not configured.
    """

    customer_id: str
    name: str
    key: str
    coverage: CustomerCoverage | None


class AuditCustomerDefault(TypedDict):
    customer_preference: Literal["UAES", "理想", "蔚来"] | None
    revision: int


class AuditCustomerDefaultRequest(TypedDict):
    customer_preference: Literal["UAES", "理想", "蔚来"]
    expected_revision: int
    confirmed: Literal[True]


class AuditCustomerCatalog(TypedDict):
    """Registered customers, customer names on current rules that match no registered customer (as recorded), and the
    one name of every document type code the product shows."""

    customers: list[AuditCustomer]
    unregistered: list[str]
    type_names: dict[str, str]
    document_suffixes: NotRequired[list[str]]
    photo_suffixes: NotRequired[list[str]]


class AuditSupportInfo(TypedDict):
    """Current confirmed service configuration, not invented fallback contacts."""

    state: Literal["configured", "unavailable"]
    config_version: str | None
    phone: str | None
    email: str | None
    service_hours: str | None
    qr_available: bool


class LibraryTemplate(TypedDict):
    """One built-in customer template; `filename` is the clean download name and `document_type` names `type_code`."""

    id: str
    name: str
    document_type: str
    extension: str
    filename: str
    byte_size: int
    type_code: str


class TemplateCoverage(TypedDict):
    """Template coverage N_t/M against the customer's versioned type set M."""

    version: str
    effective_from: str
    total: int
    covered: int


class LibraryCustomer(TypedDict):
    id: str
    name: str
    templates: list[LibraryTemplate]
    # Null when the customer's type set M is not configured; no ratio is shown then.
    coverage: TemplateCoverage | None


class TemplateLibrary(TypedDict):
    customers: list[LibraryCustomer]


class TemplateSaveRequest(TypedDict):
    folder_token: str
    template_ids: NotRequired[list[str]]


class TemplateSaveResult(TypedDict):
    """saved: written now; exists: a same-name file was already there; failed: nothing was written; unknown: Feishu has not confirmed."""

    template_id: str
    filename: str
    state: Literal["saved", "exists", "failed", "unknown"]
    file_token: str | None
    reason: str | None


class TemplateSaveResponse(TypedDict):
    customer_id: str
    folder_token: str
    results: list[TemplateSaveResult]


class TemplateSubmissionFile(TypedDict):
    file_id: str
    version_id: str


class TemplateSubmissionRequest(TypedDict):
    request_id: str
    customer: NotRequired[str | None]
    files: list[TemplateSubmissionFile]


class TemplateSubmissionReceipt(TypedDict):
    request_id: str
    state: Literal["received"]
    file_count: int
    created_at: str


def add_ui_contract(app: FastAPI) -> None:
    """Extend native OpenAPI components, without documenting fake endpoints."""
    native_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        spec = native_openapi()
        schemas = spec.setdefault("components", {}).setdefault("schemas", {})
        runtime_schemas = set(schemas)
        definitions = {}
        for contract in (
            AuditTask,
            AuditFileDisplayReceipt,
            AuditUploadItem,
            AuditReportUpdate,
            AuditShareTargetsPage,
            AuditShareReadRequest,
            AuditArchivePage,
            AuditHistoryPage,
            AuditHistoryDetail,
            AuditCustomerCatalog,
            AuditSupportInfo,
            AuditUsagePage,
        ):
            root = TypeAdapter(contract).json_schema(ref_template="#/components/schemas/{model}")
            definitions.update(root.pop("$defs", {}))
            definitions[contract.__name__] = root
        for name, definition in definitions.items():
            if name in schemas:
                existing = {key: value for key, value in schemas[name].items() if key != "x-contract-stage"}
                if existing != definition:
                    raise ValueError(f"conflicting OpenAPI schema: {name}")
            else:
                schemas[name] = definition
        for name in definitions:
            if name.startswith("Audit") and name not in runtime_schemas:
                schemas[name]["x-contract-stage"] = "ui-draft"
        return spec

    app.openapi = openapi  # type: ignore[method-assign]  # FastAPI's schema-extension hook.

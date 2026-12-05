"""
models/schemas.py  (Developer 1)

Shared data contracts for FlowPilot AI.

Everything in this file is plain Pydantic (v2). There is NO Streamlit code and
NO database code here. The teammate (frontend + database) imports models and
enums from this file and implements the `RequestRepository` interface at the
bottom.

Conventions used everywhere:
  * IDs are strings (e.g. "REQ-001"). The DATABASE assigns them, so they are
    `None` on objects that have not been saved yet.
  * Money is a `Decimal` (never a float) in `currency` (default INR),
    with at most 2 decimal places.
  * Datetimes are timezone-naive UTC unless the database says otherwise.

Human decisions vs AI advice:
  * `ApprovalDecision` and `Escalation` are records of what a HUMAN did.
  * `NextActionRecommendation`, `RequestSummary`, etc. are AI ADVICE.
  * No field links the two, and the AI engine only ever returns advice models,
    so the AI can never create or change a decision.

SECURITY NOTE - what Pydantic can and cannot do:
  Pydantic only checks that the data we are GIVEN is internally consistent
  (for example "a decision labelled `approve` by an `employee` is invalid").
  It cannot know who is really logged in, who owns a request, or which
  manager/authority is assigned to it. Those facts live in the database, so
  modules/workflow.py MUST verify them itself (see the checklists in the
  `ApprovalDecision` and `Escalation` docstrings). A role written inside a
  decision is only a claim until workflow.py has checked it.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Dict, List, Optional, Protocol, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _utc_now() -> datetime:
    """Current UTC time (helper used as a default factory)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 1. ENUMS - the fixed vocabulary shared by all modules
# ---------------------------------------------------------------------------

class UserRole(str, Enum):
    """The role of a person using the system."""
    EMPLOYEE = "employee"                    # submits requests
    MANAGER = "manager"                      # reviews, approves, rejects, escalates
    HIGHER_AUTHORITY = "higher_authority"    # gives the final decision on escalations
    ADMINISTRATOR = "administrator"          # system administration (no workflow powers)


class RequestStatus(str, Enum):
    """Every state a procurement request can be in."""
    DRAFT = "draft"                    # employee is still writing it
    SUBMITTED = "submitted"            # waiting for manager review
    INFO_REQUESTED = "info_requested"  # manager asked employee for more details
    ESCALATED = "escalated"            # sent to a higher authority
    APPROVED = "approved"              # final
    REJECTED = "rejected"              # final


# Statuses in which the requester may still edit the request's content.
EDITABLE_STATUSES: Tuple[RequestStatus, ...] = (
    RequestStatus.DRAFT,
    RequestStatus.INFO_REQUESTED,
)


class WorkflowAction(str, Enum):
    """Every action a human can take on a request."""
    SUBMIT = "submit"                  # employee: draft -> submitted
    RESUBMIT = "resubmit"              # employee: after adding requested info
    APPROVE = "approve"
    REJECT = "reject"
    REQUEST_INFO = "request_info"
    ESCALATE = "escalate"


class EscalationStatus(str, Enum):
    PENDING = "pending"                # waiting for the higher authority
    RESOLVED = "resolved"              # higher authority made the final decision


class DocumentType(str, Enum):
    PURCHASE_ORDER = "purchase_order"
    RFQ = "rfq"
    SUPPLIER_COMMUNICATION = "supplier_communication"
    PRODUCT_PROPOSITION = "product_proposition"


class Priority(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    URGENT = "urgent"


# ---------------------------------------------------------------------------
# 2. CORE BUSINESS MODELS
# ---------------------------------------------------------------------------

class ProcurementRequest(BaseModel):
    """An employee's request to buy industrial equipment."""

    model_config = ConfigDict(str_strip_whitespace=True)

    request_id: Optional[str] = None          # assigned by the database
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=1)
    requester_id: str
    requester_name: Optional[str] = None
    department: str
    # The manager responsible for reviewing this request. Set by the data
    # layer when the request is created. workflow.py checks it before letting
    # anyone approve, reject, request info or escalate.
    assigned_manager_id: Optional[str] = None

    equipment_name: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    # Decimal, never float. Must be >= 0, max 14 digits, max 2 decimal places.
    estimated_cost: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=14, decimal_places=2
    )
    currency: str = "INR"
    specifications: Dict[str, str] = Field(default_factory=dict)  # e.g. {"voltage": "415V"}
    justification: Optional[str] = None       # why the purchase is needed
    required_by_date: Optional[date] = None
    preferred_supplier: Optional[str] = None
    priority: Priority = Priority.MEDIUM

    status: RequestStatus = RequestStatus.DRAFT
    created_at: Optional[datetime] = None     # database fills these in
    updated_at: Optional[datetime] = None


class ProcurementRequestUpdate(BaseModel):
    """
    The fields a requester may change when EDITING a request.

    Only send the fields you want to change. The database should apply
    `update.model_dump(exclude_unset=True)`.

    Deliberately NOT editable here: request_id, requester_id,
    assigned_manager_id, status and timestamps. `extra="forbid"` makes
    Pydantic raise an error if someone tries to send them, so status can only
    change through a recorded decision.
    """

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: Optional[str] = Field(default=None, min_length=3, max_length=200)
    description: Optional[str] = Field(default=None, min_length=1)
    department: Optional[str] = None
    equipment_name: Optional[str] = Field(default=None, min_length=1)
    quantity: Optional[int] = Field(default=None, gt=0)
    estimated_cost: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=14, decimal_places=2
    )
    currency: Optional[str] = None
    specifications: Optional[Dict[str, str]] = None
    justification: Optional[str] = None
    required_by_date: Optional[date] = None
    preferred_supplier: Optional[str] = None
    priority: Optional[Priority] = None

    @model_validator(mode="after")
    def check_update(self) -> "ProcurementRequestUpdate":
        if not self.model_fields_set:
            raise ValueError("an update must change at least one field")
        # These fields are mandatory on a request, so they cannot be cleared.
        # (estimated_cost, justification, required_by_date and
        # preferred_supplier are optional and may be set to None.)
        for name in ("title", "description", "department", "equipment_name",
                     "quantity", "currency", "specifications", "priority"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be set to None")
        return self


class ApprovalDecision(BaseModel):
    """
    A record of ONE human action on a request. This is the audit trail.

    Records are append-only and immutable (`frozen=True`): a decision is never
    edited or deleted, a new one is added instead, so earlier decisions are
    always preserved. Each record stores who acted, in which role, what the
    status was before and after, and when. (`approver_id` is the person who
    performed the action, including employees who submit.)

    Role rules checked HERE (Pydantic):
      * submit / resubmit            -> EMPLOYEE
      * request_info                 -> MANAGER
      * escalate                     -> MANAGER
      * approve / reject from any status except ESCALATED -> MANAGER
      * approve / reject from ESCALATED                   -> HIGHER_AUTHORITY
      * from ESCALATED only approve / reject are allowed (the authority's
        decision is final) and `escalation_id` must be set.

    Checks workflow.py MUST do itself (Pydantic cannot):
      * the real role of `approver_id` (look it up, do not trust the field)
      * submit / resubmit: approver_id == request.requester_id
      * manager actions: approver_id == request.assigned_manager_id
      * the transition is allowed from the request's CURRENT status
      * escalated requests: see the checklist on `Escalation`
    """

    model_config = ConfigDict(frozen=True)

    decision_id: Optional[str] = None         # assigned by the database
    request_id: str
    approver_id: str
    approver_role: UserRole
    action: WorkflowAction
    from_status: RequestStatus
    to_status: RequestStatus
    comments: Optional[str] = None
    # Set on the final decision of an escalated request: the escalation it
    # resolves. (For the `escalate` action itself the repository may fill it in.)
    escalation_id: Optional[str] = None
    decided_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def check_decision_rules(self) -> "ApprovalDecision":
        # A rejection or a question without an explanation is not useful.
        if self.action in (WorkflowAction.REJECT, WorkflowAction.REQUEST_INFO):
            if not (self.comments and self.comments.strip()):
                raise ValueError(f"comments are required when action is '{self.action.value}'")

        # Escalated requests: the higher authority gives the final decision.
        if self.from_status == RequestStatus.ESCALATED:
            if self.action not in (WorkflowAction.APPROVE, WorkflowAction.REJECT):
                raise ValueError("an escalated request can only be approved or rejected")
            if not self.escalation_id:
                raise ValueError("escalation_id is required for a decision on an escalated request")

        # Which role may perform this action?
        if self.action in (WorkflowAction.SUBMIT, WorkflowAction.RESUBMIT):
            required_role = UserRole.EMPLOYEE
        elif self.action in (WorkflowAction.ESCALATE, WorkflowAction.REQUEST_INFO):
            required_role = UserRole.MANAGER
        elif self.from_status == RequestStatus.ESCALATED:
            required_role = UserRole.HIGHER_AUTHORITY   # approve / reject, final
        else:
            required_role = UserRole.MANAGER            # approve / reject, normal
        if self.approver_role != required_role:
            raise ValueError(
                f"action '{self.action.value}' from status '{self.from_status.value}' "
                f"requires role '{required_role.value}', got '{self.approver_role.value}'"
            )
        return self


class Escalation(BaseModel):
    """
    One escalation to a higher authority (MVP: one optional level only).

    Life cycle: created as PENDING by a manager -> RESOLVED when the higher
    authority makes the final decision. `resolution_decision_id` points to that
    final ApprovalDecision, and that decision's `escalation_id` points back
    here, so the two records are linked both ways.

    Checks workflow.py MUST do (they need database data):
      When escalating:
        * the actor's real role is MANAGER and actor == request.assigned_manager_id
        * request.status is SUBMITTED
        * repo.get_escalation(request_id) is None  (no second escalation, ever)
        * authority_id belongs to a real HIGHER_AUTHORITY, and is not the actor
      When the higher authority decides:
        * an escalation exists, and escalation.request_id == the request's id
        * escalation.status is PENDING
        * decider's id == escalation.authority_id (the ASSIGNED authority) and
          their real role is HIGHER_AUTHORITY
        * the decision's escalation_id == escalation.escalation_id
    """

    escalation_id: Optional[str] = None       # assigned by the database
    request_id: str
    escalated_by: str                         # manager who escalated
    authority_id: str                         # the assigned higher authority
    reason: str = Field(min_length=5)
    status: EscalationStatus = EscalationStatus.PENDING
    created_at: datetime = Field(default_factory=_utc_now)
    resolved_at: Optional[datetime] = None
    resolution_decision_id: Optional[str] = None  # the authority's final ApprovalDecision

    @model_validator(mode="after")
    def check_escalation_rules(self) -> "Escalation":
        if self.escalated_by == self.authority_id:
            raise ValueError("escalated_by and authority_id must be different people")
        if self.status == EscalationStatus.RESOLVED:
            if self.resolved_at is None or not self.resolution_decision_id:
                raise ValueError("a resolved escalation needs resolved_at and resolution_decision_id")
        else:
            if self.resolved_at is not None or self.resolution_decision_id is not None:
                raise ValueError("a pending escalation cannot have resolution details")
        return self


class WorkflowStep(BaseModel):
    """
    One step of a WorkflowDefinition.

    `responsible_role` is one of our four fixed roles, so AI output stays
    inside known values. If the plain-English text names a more specific job
    title (e.g. "Finance Head"), keep it in `role_label`.
    """
    step_id: str
    name: str
    description: str = ""
    responsible_role: UserRole
    role_label: Optional[str] = None          # original title from the text, e.g. "Finance Head"
    # Human-readable note such as "only if cost is above 50,000".
    # It is information for reviewers and is NEVER executed as code.
    condition: Optional[str] = None
    allowed_actions: List[WorkflowAction] = Field(default_factory=list)


class WorkflowDefinition(BaseModel):
    """
    A structured DESCRIPTION of an approval process, normally produced by
    ai_engine.generate_workflow(description) from plain English.

    It is data only. The real state machine in modules/workflow.py is fixed
    Python code; a generated definition never changes how requests execute
    until a human reviews it.
    """
    name: str
    description: str = ""
    source_description: Optional[str] = None   # the original plain-English text
    steps: List[WorkflowStep] = Field(min_length=1)   # in order
    is_ai_generated: bool = False
    requires_human_review: bool = True

    @field_validator("steps")
    @classmethod
    def step_ids_must_be_unique(cls, steps: List[WorkflowStep]) -> List[WorkflowStep]:
        ids = [s.step_id for s in steps]
        if len(ids) != len(set(ids)):
            raise ValueError("step_id values must be unique within a workflow")
        return steps

    @model_validator(mode="after")
    def ai_output_needs_review(self) -> "WorkflowDefinition":
        if self.is_ai_generated and not self.requires_human_review:
            raise ValueError("AI-generated workflows must require human review")
        return self


class GeneratedDocument(BaseModel):
    """Metadata for a generated Word draft. The .docx itself lives on disk."""

    document_id: Optional[str] = None          # assigned by the database
    request_id: str
    document_type: DocumentType
    title: str
    file_path: str                             # where the .docx was saved
    content_preview: str = ""                  # first lines, for the UI
    is_draft: bool = True
    requires_human_review: bool = True
    generated_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def always_a_draft(self) -> "GeneratedDocument":
        # Safety rule: nothing generated by the system is ever final.
        if not (self.is_draft and self.requires_human_review):
            raise ValueError("generated documents must be drafts that require human review")
        return self


# ---------------------------------------------------------------------------
# 3. AI OUTPUT MODELS - ADVICE ONLY. These are never human decisions.
# ---------------------------------------------------------------------------

class RequestSummary(BaseModel):
    headline: str                              # one-line summary
    key_points: List[str] = Field(default_factory=list)
    risks_or_concerns: List[str] = Field(default_factory=list)


class MissingInformationReport(BaseModel):
    missing_fields: List[str] = Field(default_factory=list)
    questions_for_requester: List[str] = Field(default_factory=list)
    is_complete: bool = False


class RecommendedAction(BaseModel):
    action: WorkflowAction
    rationale: str


class NextActionRecommendation(BaseModel):
    """ADVICE for the manager. The AI never performs the action itself."""
    recommendations: List[RecommendedAction] = Field(default_factory=list)
    is_advisory_only: bool = True

    @field_validator("is_advisory_only")
    @classmethod
    def must_stay_advisory(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("AI recommendations are advisory only")
        return value


class SupplierEmailDraft(BaseModel):
    subject: str
    body: str


class ProductProposition(BaseModel):
    title: str
    summary: str
    benefits: List[str] = Field(default_factory=list)
    considerations: List[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 4. WORKFLOW RESULT - what workflow.py returns to the frontend
# ---------------------------------------------------------------------------

class WorkflowResult(BaseModel):
    """Outcome of process_workflow / escalate_request."""
    request_id: str
    success: bool
    previous_status: Optional[RequestStatus] = None
    new_status: Optional[RequestStatus] = None
    message: str = ""
    decision: Optional[ApprovalDecision] = None   # set only after it was saved
    escalation: Optional[Escalation] = None       # set only after it was saved


# ---------------------------------------------------------------------------
# 5. SHARED INTERFACE - what the DATABASE developer must implement
# ---------------------------------------------------------------------------

class RepositoryError(Exception):
    """Raised when a save/load fails. We never pretend a save worked."""


class RequestNotFoundError(RepositoryError):
    """Raised when a request_id does not exist."""


class UserNotFoundError(RepositoryError):
    """Raised when a user_id does not exist."""


class StateConflictError(RepositoryError):
    """
    Raised when the data changed or is not in the expected state, e.g. the
    request is no longer in `decision.from_status`, the escalation is not
    pending, an escalation already exists, or editing a non-editable request.
    Nothing is written when this is raised.
    """


class RequestRepository(Protocol):
    """
    The functions workflow.py and documents.py expect from the data layer.

    General rules:
      * Raise RequestNotFoundError / UserNotFoundError for unknown IDs.
      * Raise StateConflictError when the stored state does not allow the
        change (see each method).
      * Raise RepositoryError when a write fails. Never return fake success.
      * Return the SAVED object (with database-assigned IDs filled in), and
        only AFTER the transaction has committed.
      * Decisions are append-only: there is deliberately NO method to edit or
        delete a decision, so the audit history is always preserved.

    ATOMIC WRITES - use ONE database transaction per method
    (e.g. `with conn:` in sqlite3: commit on success, rollback on any error).
    Status, decision, escalation and activity log must never get out of sync,
    so workflow.py never changes them with separate calls.

    apply_decision(decision) - one transaction:
      1. Change the request status to decision.to_status ONLY IF it is still
         decision.from_status (e.g. `UPDATE ... WHERE status = ?` and check
         that exactly one row changed). Otherwise raise StateConflictError.
         This stops two people acting on the same request at once.
      2. Insert the decision row.
      3. If decision.escalation_id is set: mark that escalation RESOLVED
         (resolved_at = decision.decided_at, resolution_decision_id = the new
         decision's ID) ONLY IF it is still PENDING and belongs to
         decision.request_id. Otherwise raise StateConflictError.
      4. Insert the activity-log row, if the database keeps a separate log.
      If any step fails, roll back everything.

    apply_escalation(escalation, decision) - one transaction:
      1. Change status to ESCALATED only if it is still decision.from_status
         (SUBMITTED), and only if the request has no escalation yet
         (StateConflictError otherwise).
      2. Insert the escalation, then the decision (with its escalation_id
         filled in with the new escalation's ID).
      3. Insert the activity-log row, if any.
      If any step fails, roll back everything.

    Meaning of the list queries:
      * pending   = status SUBMITTED and assigned_manager_id == manager_id
      * escalated = status ESCALATED and the request's escalation has
                    authority_id == authority_id
    """

    # --- users --------------------------------------------------------------
    def get_user_role(self, user_id: str) -> UserRole:
        """The REAL role of a user, from the database (workflow.py trusts this, not the caller)."""
        ...

    # --- requests -----------------------------------------------------------
    def create_request(self, request: ProcurementRequest) -> ProcurementRequest:
        """Save a new request (request.request_id is None). Return it with its ID and created_at set."""
        ...

    def get_request(self, request_id: str) -> ProcurementRequest: ...

    def update_request(self, request_id: str, request_data: ProcurementRequestUpdate) -> ProcurementRequest:
        """
        Apply `request_data.model_dump(exclude_unset=True)` and set updated_at.
        Raise StateConflictError unless the request's status is in
        EDITABLE_STATUSES (check and update in the same transaction).
        It never changes status; status only changes via apply_decision.
        """
        ...

    def get_all_requests(self) -> List[ProcurementRequest]: ...

    def get_requests_by_requester(self, requester_id: str) -> List[ProcurementRequest]: ...

    def get_pending_requests(self, manager_id: str) -> List[ProcurementRequest]: ...

    def get_escalated_requests(self, authority_id: str) -> List[ProcurementRequest]: ...

    # --- decisions and escalations (atomic, see above) ---------------------
    def apply_decision(self, decision: ApprovalDecision) -> ApprovalDecision: ...

    def apply_escalation(
        self, escalation: Escalation, decision: ApprovalDecision
    ) -> Tuple[Escalation, ApprovalDecision]: ...

    def get_decisions(self, request_id: str) -> List[ApprovalDecision]:
        """All decisions for a request, oldest first. Empty list if none."""
        ...

    def get_escalation(self, request_id: str) -> Optional[Escalation]:
        """The request's escalation, or None. At most one exists (MVP: one level)."""
        ...

    # --- documents ----------------------------------------------------------
    def save_document(self, document: GeneratedDocument) -> GeneratedDocument: ...

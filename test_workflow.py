"""
tests/test_workflow.py  (Developer 1)

Tests for modules/workflow.py.

The real database is written by Developer 2, so these tests use a TEMPORARY
in-memory repository (InMemoryRepository below). It follows the rules written
in the RequestRepository docstring in models/schemas.py, including the
"check the status is still what we expect" rule and all-or-nothing writes.

Run from the project root (the folder that contains models/ and modules/):
    python -m pytest tests/test_workflow.py -v
"""

from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pytest

from models.schemas import (
    ApprovalDecision,
    Escalation,
    EscalationStatus,
    GeneratedDocument,
    ProcurementRequest,
    ProcurementRequestUpdate,
    RepositoryError,
    RequestNotFoundError,
    RequestStatus,
    StateConflictError,
    UserNotFoundError,
    UserRole,
    WorkflowAction,
)
from modules.workflow import (
    InvalidTransitionError,
    PermissionDeniedError,
    WorkflowError,
    escalate_request,
    get_next_actions,
    process_workflow,
    validate_escalation,
    validate_transition,
)

S = RequestStatus
A = WorkflowAction


# ---------------------------------------------------------------------------
# TEMPORARY MOCK of the repository (the real one is Developer 2's job)
# ---------------------------------------------------------------------------

class InMemoryRepository:
    """Stores everything in Python dictionaries and lists. For tests only."""

    def __init__(self) -> None:
        self.users: Dict[str, UserRole] = {}
        self.requests: Dict[str, ProcurementRequest] = {}
        self.decisions: List[ApprovalDecision] = []
        self.escalations: List[Escalation] = []
        self._counter = 0

    def _new_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    # --- helper used by the tests (not part of the real interface) --------
    def add_user(self, user_id: str, role: UserRole) -> None:
        self.users[user_id] = role

    # --- users -------------------------------------------------------------
    def get_user_role(self, user_id: str) -> UserRole:
        if user_id not in self.users:
            raise UserNotFoundError(f"user '{user_id}' not found")
        return self.users[user_id]

    # --- requests ----------------------------------------------------------
    def create_request(self, request: ProcurementRequest) -> ProcurementRequest:
        saved = request.model_copy(update={"request_id": self._new_id("REQ"), "created_at": datetime.now()})
        self.requests[saved.request_id] = saved
        return saved

    def get_request(self, request_id: str) -> ProcurementRequest:
        if request_id not in self.requests:
            raise RequestNotFoundError(f"request '{request_id}' not found")
        return self.requests[request_id]

    def update_request(self, request_id: str, request_data: ProcurementRequestUpdate) -> ProcurementRequest:
        raise NotImplementedError("not needed by the workflow tests")

    def get_all_requests(self) -> List[ProcurementRequest]:
        return list(self.requests.values())

    def get_requests_by_requester(self, requester_id: str) -> List[ProcurementRequest]:
        return [r for r in self.requests.values() if r.requester_id == requester_id]

    def get_pending_requests(self, manager_id: str) -> List[ProcurementRequest]:
        return [r for r in self.requests.values()
                if r.status == S.SUBMITTED and r.assigned_manager_id == manager_id]

    def get_escalated_requests(self, authority_id: str) -> List[ProcurementRequest]:
        ids = {e.request_id for e in self.escalations if e.authority_id == authority_id}
        return [r for r in self.requests.values() if r.status == S.ESCALATED and r.request_id in ids]

    # --- decisions and escalations (all-or-nothing) ------------------------
    def apply_decision(self, decision: ApprovalDecision) -> ApprovalDecision:
        request = self.get_request(decision.request_id)
        if request.status != decision.from_status:
            raise StateConflictError("request is no longer in the expected status")

        escalation = None
        if decision.escalation_id:
            escalation = next((e for e in self.escalations if e.escalation_id == decision.escalation_id), None)
            if (escalation is None or escalation.request_id != decision.request_id
                    or escalation.status != EscalationStatus.PENDING):
                raise StateConflictError("escalation is not pending for this request")

        # All checks passed: now write everything.
        saved = decision.model_copy(update={"decision_id": self._new_id("DEC")})
        self.requests[request.request_id] = request.model_copy(
            update={"status": decision.to_status, "updated_at": decision.decided_at})
        self.decisions.append(saved)
        if escalation is not None:
            resolved = escalation.model_copy(update={
                "status": EscalationStatus.RESOLVED,
                "resolved_at": decision.decided_at,
                "resolution_decision_id": saved.decision_id,
            })
            self.escalations[self.escalations.index(escalation)] = resolved
        return saved

    def apply_escalation(self, escalation: Escalation, decision: ApprovalDecision
                         ) -> Tuple[Escalation, ApprovalDecision]:
        request = self.get_request(escalation.request_id)
        if request.status != decision.from_status:
            raise StateConflictError("request is no longer in the expected status")
        if any(e.request_id == escalation.request_id for e in self.escalations):
            raise StateConflictError("request already has an escalation")

        saved_escalation = escalation.model_copy(update={"escalation_id": self._new_id("ESC")})
        saved_decision = decision.model_copy(update={
            "decision_id": self._new_id("DEC"),
            "escalation_id": saved_escalation.escalation_id,
        })
        self.requests[request.request_id] = request.model_copy(
            update={"status": decision.to_status, "updated_at": decision.decided_at})
        self.escalations.append(saved_escalation)
        self.decisions.append(saved_decision)
        return saved_escalation, saved_decision

    def get_decisions(self, request_id: str) -> List[ApprovalDecision]:
        return [d for d in self.decisions if d.request_id == request_id]

    def get_escalation(self, request_id: str) -> Optional[Escalation]:
        return next((e for e in self.escalations if e.request_id == request_id), None)

    def save_document(self, document: GeneratedDocument) -> GeneratedDocument:
        return document


class BrokenRepository(InMemoryRepository):
    """A repository whose database 'fails' while saving. Nothing may change."""

    def apply_decision(self, decision):
        raise RepositoryError("disk full")

    def apply_escalation(self, escalation, decision):
        raise RepositoryError("disk full")


# ---------------------------------------------------------------------------
# Test data: who exists in our pretend company
# ---------------------------------------------------------------------------
#   emp1, emp2 = employees          mgr1, mgr2 = managers
#   auth1, auth2 = higher authorities          admin1 = administrator
# Request owner is emp1; assigned manager is mgr1.

def make_repo(repo_class=InMemoryRepository) -> InMemoryRepository:
    repo = repo_class()
    for user_id, role in [
        ("emp1", UserRole.EMPLOYEE), ("emp2", UserRole.EMPLOYEE),
        ("mgr1", UserRole.MANAGER), ("mgr2", UserRole.MANAGER),
        ("auth1", UserRole.HIGHER_AUTHORITY), ("auth2", UserRole.HIGHER_AUTHORITY),
        ("admin1", UserRole.ADMINISTRATOR),
    ]:
        repo.add_user(user_id, role)
    return repo


def add_request(repo, status=S.DRAFT, manager="mgr1") -> str:
    """Store a request directly in the given status and return its ID."""
    request = ProcurementRequest(
        title="Cartridge dust collector", description="Replace the old unit",
        requester_id="emp1", department="Plant", equipment_name="Dust collector",
        quantity=1, assigned_manager_id=manager, status=status,
    )
    return repo.create_request(request).request_id


def escalated_request(repo) -> str:
    """A request that mgr1 has escalated to auth1."""
    request_id = add_request(repo, S.SUBMITTED)
    result = escalate_request(request_id, "auth1", "Cost is above my limit", "mgr1", repo)
    assert result.success, result.message
    return request_id


@pytest.fixture
def repo():
    return make_repo()


# ---------------------------------------------------------------------------
# validate_transition
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status, action, expected", [
    (S.DRAFT, A.SUBMIT, S.SUBMITTED),
    (S.SUBMITTED, A.APPROVE, S.APPROVED),
    (S.SUBMITTED, A.REJECT, S.REJECTED),
    (S.SUBMITTED, A.REQUEST_INFO, S.INFO_REQUESTED),
    (S.SUBMITTED, A.ESCALATE, S.ESCALATED),
    (S.INFO_REQUESTED, A.RESUBMIT, S.SUBMITTED),
    (S.ESCALATED, A.APPROVE, S.APPROVED),
    (S.ESCALATED, A.REJECT, S.REJECTED),
])
def test_valid_transitions(status, action, expected):
    assert validate_transition(status, action) == expected


@pytest.mark.parametrize("status, action", [
    (S.DRAFT, A.APPROVE),            # cannot approve before submitting
    (S.INFO_REQUESTED, A.APPROVE),   # employee must resubmit first
    (S.ESCALATED, A.ESCALATE),       # only one escalation level
    (S.ESCALATED, A.REQUEST_INFO),   # the authority's decision is final
    (S.APPROVED, A.REJECT),          # final states never change
    (S.REJECTED, A.APPROVE),
    (S.SUBMITTED, A.SUBMIT),
])
def test_invalid_transitions_are_rejected(status, action):
    with pytest.raises(InvalidTransitionError):
        validate_transition(status, action)


# ---------------------------------------------------------------------------
# 1 and 5. Employee submits / resubmits
# ---------------------------------------------------------------------------

def test_employee_submits_own_request(repo):
    request_id = add_request(repo, S.DRAFT)
    result = process_workflow(request_id, A.SUBMIT, "emp1", repo)
    assert result.success
    assert (result.previous_status, result.new_status) == (S.DRAFT, S.SUBMITTED)
    assert repo.get_request(request_id).status == S.SUBMITTED
    assert result.decision.approver_role == UserRole.EMPLOYEE


def test_employee_cannot_submit_someone_elses_request(repo):
    request_id = add_request(repo, S.DRAFT)
    result = process_workflow(request_id, A.SUBMIT, "emp2", repo)
    assert not result.success
    assert repo.get_request(request_id).status == S.DRAFT


def test_manager_cannot_submit(repo):
    request_id = add_request(repo, S.DRAFT)
    assert not process_workflow(request_id, A.SUBMIT, "mgr1", repo).success


def test_employee_resubmits_after_info_request(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert process_workflow(request_id, A.REQUEST_INFO, "mgr1", repo, comments="Add voltage").success
    result = process_workflow(request_id, A.RESUBMIT, "emp1", repo)
    assert result.success
    assert repo.get_request(request_id).status == S.SUBMITTED


# ---------------------------------------------------------------------------
# 2, 3, 4. Manager approves / rejects / requests information
# ---------------------------------------------------------------------------

def test_manager_approves(repo):
    request_id = add_request(repo, S.SUBMITTED)
    result = process_workflow(request_id, A.APPROVE, "mgr1", repo, comments="Within budget")
    assert result.success and result.new_status == S.APPROVED
    saved = repo.get_decisions(request_id)
    assert len(saved) == 1
    assert saved[0].approver_id == "mgr1" and saved[0].approver_role == UserRole.MANAGER
    assert saved[0].comments == "Within budget"


def test_approve_does_not_need_comments(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert process_workflow(request_id, A.APPROVE, "mgr1", repo).success


def test_manager_rejects_with_comments(repo):
    request_id = add_request(repo, S.SUBMITTED)
    result = process_workflow(request_id, A.REJECT, "mgr1", repo, comments="Over budget")
    assert result.success and result.new_status == S.REJECTED


@pytest.mark.parametrize("comments", [None, "", "   "])
def test_reject_without_comments_fails_and_changes_nothing(repo, comments):
    request_id = add_request(repo, S.SUBMITTED)
    result = process_workflow(request_id, A.REJECT, "mgr1", repo, comments=comments)
    assert not result.success
    assert "comment" in result.message.lower()
    assert repo.get_request(request_id).status == S.SUBMITTED
    assert repo.get_decisions(request_id) == []


def test_request_info_needs_comments(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert not process_workflow(request_id, A.REQUEST_INFO, "mgr1", repo).success
    result = process_workflow(request_id, A.REQUEST_INFO, "mgr1", repo, comments="Which model?")
    assert result.success and result.new_status == S.INFO_REQUESTED


# ---------------------------------------------------------------------------
# Never trust the caller: role, owner and assignment checks
# ---------------------------------------------------------------------------

def test_employee_cannot_approve(repo):
    request_id = add_request(repo, S.SUBMITTED)
    result = process_workflow(request_id, A.APPROVE, "emp1", repo)
    assert not result.success
    assert repo.get_request(request_id).status == S.SUBMITTED


def test_manager_who_is_not_assigned_cannot_approve(repo):
    request_id = add_request(repo, S.SUBMITTED, manager="mgr1")
    assert not process_workflow(request_id, A.APPROVE, "mgr2", repo).success


def test_request_without_assigned_manager_cannot_be_approved(repo):
    request_id = add_request(repo, S.SUBMITTED, manager=None)
    result = process_workflow(request_id, A.APPROVE, "mgr1", repo)
    assert not result.success and "no assigned manager" in result.message


def test_higher_authority_cannot_approve_a_normal_request(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert not process_workflow(request_id, A.APPROVE, "auth1", repo).success


def test_administrator_has_no_workflow_powers(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert not process_workflow(request_id, A.APPROVE, "admin1", repo).success


def test_unknown_actor_is_rejected(repo):
    request_id = add_request(repo, S.SUBMITTED)
    result = process_workflow(request_id, A.APPROVE, "ghost", repo)
    assert not result.success and "not found" in result.message.lower()


def test_unknown_request_returns_failure(repo):
    result = process_workflow("REQ-999", A.APPROVE, "mgr1", repo)
    assert not result.success and "not found" in result.message.lower()


def test_invalid_transition_through_process_workflow(repo):
    request_id = add_request(repo, S.DRAFT)
    result = process_workflow(request_id, A.APPROVE, "mgr1", repo)
    assert not result.success
    assert result.previous_status == S.DRAFT and result.new_status is None


def test_final_requests_cannot_change(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert process_workflow(request_id, A.APPROVE, "mgr1", repo).success
    assert not process_workflow(request_id, A.REJECT, "mgr1", repo, comments="Changed my mind").success
    assert repo.get_request(request_id).status == S.APPROVED


def test_process_workflow_refuses_escalate_action(repo):
    request_id = add_request(repo, S.SUBMITTED)
    result = process_workflow(request_id, A.ESCALATE, "mgr1", repo)
    assert not result.success and "escalate_request" in result.message


# ---------------------------------------------------------------------------
# 6. Manager escalates
# ---------------------------------------------------------------------------

def test_manager_escalates(repo):
    request_id = add_request(repo, S.SUBMITTED)
    result = escalate_request(request_id, "auth1", "Cost is above my limit", "mgr1", repo)
    assert result.success and result.new_status == S.ESCALATED
    assert result.escalation.authority_id == "auth1"
    assert result.escalation.status == EscalationStatus.PENDING
    assert result.decision.action == A.ESCALATE
    assert result.decision.escalation_id == result.escalation.escalation_id
    assert repo.get_request(request_id).status == S.ESCALATED


def test_escalation_needs_a_reason(repo):
    request_id = add_request(repo, S.SUBMITTED)
    for reason in ("", "   ", "no"):
        assert not escalate_request(request_id, "auth1", reason, "mgr1", repo).success
    assert repo.get_request(request_id).status == S.SUBMITTED


def test_only_assigned_manager_can_escalate(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert not escalate_request(request_id, "auth1", "Too costly", "mgr2", repo).success
    assert not escalate_request(request_id, "auth1", "Too costly", "emp1", repo).success
    assert not escalate_request(request_id, "auth1", "Too costly", "auth1", repo).success


def test_cannot_escalate_to_a_non_authority(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert not escalate_request(request_id, "mgr2", "Too costly", "mgr1", repo).success
    assert not escalate_request(request_id, "emp2", "Too costly", "mgr1", repo).success
    assert not escalate_request(request_id, "nobody", "Too costly", "mgr1", repo).success


def test_cannot_escalate_to_yourself(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert not escalate_request(request_id, "mgr1", "Too costly", "mgr1", repo).success


def test_cannot_escalate_twice(repo):
    request_id = escalated_request(repo)
    result = escalate_request(request_id, "auth2", "Try another authority", "mgr1", repo)
    assert not result.success
    assert repo.get_escalation(request_id).authority_id == "auth1"


def test_cannot_escalate_from_wrong_status(repo):
    request_id = add_request(repo, S.DRAFT)
    assert not escalate_request(request_id, "auth1", "Too costly", "mgr1", repo).success


# ---------------------------------------------------------------------------
# 7. Higher authority makes the final decision
# ---------------------------------------------------------------------------

def test_authority_approves_escalated_request_and_links_escalation(repo):
    request_id = escalated_request(repo)
    result = process_workflow(request_id, A.APPROVE, "auth1", repo, comments="Approved")
    assert result.success and result.new_status == S.APPROVED

    escalation = repo.get_escalation(request_id)
    assert escalation.status == EscalationStatus.RESOLVED
    assert escalation.resolution_decision_id == result.decision.decision_id
    assert result.decision.escalation_id == escalation.escalation_id
    assert result.decision.approver_role == UserRole.HIGHER_AUTHORITY


def test_authority_rejects_escalated_request_with_comments(repo):
    request_id = escalated_request(repo)
    result = process_workflow(request_id, A.REJECT, "auth1", repo, comments="No budget")
    assert result.success and result.new_status == S.REJECTED


def test_authority_reject_needs_comments(repo):
    request_id = escalated_request(repo)
    assert not process_workflow(request_id, A.REJECT, "auth1", repo).success
    assert repo.get_request(request_id).status == S.ESCALATED


def test_unassigned_authority_cannot_decide(repo):
    request_id = escalated_request(repo)   # assigned to auth1
    result = process_workflow(request_id, A.APPROVE, "auth2", repo)
    assert not result.success and "assigned" in result.message
    assert repo.get_request(request_id).status == S.ESCALATED


def test_manager_cannot_decide_after_escalation(repo):
    request_id = escalated_request(repo)
    assert not process_workflow(request_id, A.APPROVE, "mgr1", repo).success
    assert not process_workflow(request_id, A.REJECT, "mgr1", repo, comments="x y z").success


def test_authority_cannot_request_info(repo):
    request_id = escalated_request(repo)
    assert not process_workflow(request_id, A.REQUEST_INFO, "auth1", repo, comments="More?").success


def test_authority_cannot_decide_twice(repo):
    request_id = escalated_request(repo)
    assert process_workflow(request_id, A.APPROVE, "auth1", repo).success
    assert not process_workflow(request_id, A.REJECT, "auth1", repo, comments="Too late").success


# ---------------------------------------------------------------------------
# validate_escalation
# ---------------------------------------------------------------------------

def test_validate_escalation_returns_pending_escalation(repo):
    request_id = escalated_request(repo)
    escalation = validate_escalation(request_id, "auth1", repo)
    assert escalation.request_id == request_id and escalation.status == EscalationStatus.PENDING


def test_validate_escalation_rejects_wrong_authority_or_missing_escalation(repo):
    request_id = escalated_request(repo)
    with pytest.raises(PermissionDeniedError):
        validate_escalation(request_id, "auth2", repo)
    other_id = add_request(repo, S.SUBMITTED)
    with pytest.raises(WorkflowError):
        validate_escalation(other_id, "auth1", repo)


def test_validate_escalation_rejects_resolved_escalation(repo):
    request_id = escalated_request(repo)
    process_workflow(request_id, A.APPROVE, "auth1", repo)
    with pytest.raises(WorkflowError):
        validate_escalation(request_id, "auth1", repo)


# ---------------------------------------------------------------------------
# Database failures: never pretend a save worked
# ---------------------------------------------------------------------------

def test_failed_save_returns_failure_and_changes_nothing():
    repo = make_repo(BrokenRepository)
    request_id = add_request(repo, S.SUBMITTED)
    result = process_workflow(request_id, A.APPROVE, "mgr1", repo)
    assert not result.success and "nothing was saved" in result.message
    assert repo.get_request(request_id).status == S.SUBMITTED
    assert result.decision is None


def test_failed_escalation_save_returns_failure():
    repo = make_repo(BrokenRepository)
    request_id = add_request(repo, S.SUBMITTED)
    result = escalate_request(request_id, "auth1", "Too costly", "mgr1", repo)
    assert not result.success and result.escalation is None
    assert repo.get_request(request_id).status == S.SUBMITTED


def test_state_conflict_is_reported():
    """Someone else changes the request between our check and our save."""

    class RacingRepository(InMemoryRepository):
        def apply_decision(self, decision):
            request = self.requests[decision.request_id]
            self.requests[decision.request_id] = request.model_copy(update={"status": S.REJECTED})
            return super().apply_decision(decision)

    repo = make_repo(RacingRepository)
    request_id = add_request(repo, S.SUBMITTED)
    result = process_workflow(request_id, A.APPROVE, "mgr1", repo)
    assert not result.success and "changed by someone else" in result.message
    assert repo.decisions == []


# ---------------------------------------------------------------------------
# get_next_actions
# ---------------------------------------------------------------------------

def test_next_actions_for_draft(repo):
    request_id = add_request(repo, S.DRAFT)
    assert get_next_actions(request_id, "emp1", repo) == [A.SUBMIT]
    assert get_next_actions(request_id, "emp2", repo) == []
    assert get_next_actions(request_id, "mgr1", repo) == []


def test_next_actions_for_submitted(repo):
    request_id = add_request(repo, S.SUBMITTED)
    assert get_next_actions(request_id, "mgr1", repo) == [A.APPROVE, A.REJECT, A.REQUEST_INFO, A.ESCALATE]
    assert get_next_actions(request_id, "mgr2", repo) == []
    assert get_next_actions(request_id, "emp1", repo) == []
    assert get_next_actions(request_id, "auth1", repo) == []


def test_next_actions_for_info_requested(repo):
    request_id = add_request(repo, S.INFO_REQUESTED)
    assert get_next_actions(request_id, "emp1", repo) == [A.RESUBMIT]
    assert get_next_actions(request_id, "mgr1", repo) == []


def test_next_actions_for_escalated(repo):
    request_id = escalated_request(repo)
    assert get_next_actions(request_id, "auth1", repo) == [A.APPROVE, A.REJECT]
    assert get_next_actions(request_id, "auth2", repo) == []
    assert get_next_actions(request_id, "mgr1", repo) == []


def test_next_actions_for_final_request_is_empty(repo):
    request_id = add_request(repo, S.SUBMITTED)
    process_workflow(request_id, A.APPROVE, "mgr1", repo)
    for user in ("emp1", "mgr1", "auth1", "admin1"):
        assert get_next_actions(request_id, user, repo) == []


def test_next_actions_unknown_request_raises(repo):
    with pytest.raises(RequestNotFoundError):
        get_next_actions("REQ-999", "mgr1", repo)


# ---------------------------------------------------------------------------
# Full journey and audit history
# ---------------------------------------------------------------------------

def test_full_journey_keeps_complete_audit_history(repo):
    request_id = add_request(repo, S.DRAFT)

    assert process_workflow(request_id, A.SUBMIT, "emp1", repo).success
    assert process_workflow(request_id, A.REQUEST_INFO, "mgr1", repo, comments="Add voltage").success
    assert process_workflow(request_id, A.RESUBMIT, "emp1", repo).success
    assert escalate_request(request_id, "auth1", "Cost is above my limit", "mgr1", repo).success
    assert process_workflow(request_id, A.APPROVE, "auth1", repo, comments="Approved").success

    history = repo.get_decisions(request_id)
    assert [d.action for d in history] == [A.SUBMIT, A.REQUEST_INFO, A.RESUBMIT, A.ESCALATE, A.APPROVE]
    assert [d.approver_id for d in history] == ["emp1", "mgr1", "emp1", "mgr1", "auth1"]
    # Every record chains onto the previous one.
    for earlier, later in zip(history, history[1:]):
        assert earlier.to_status == later.from_status
    assert repo.get_request(request_id).status == S.APPROVED

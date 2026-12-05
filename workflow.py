"""
modules/workflow.py  (Developer 1)

The deterministic approval workflow of FlowPilot AI.

WHAT THIS FILE DOES
  1. Holds the table of legal status changes (TRANSITIONS).
  2. For every action, checks WHO is acting (their real role, ownership,
     assigned manager, assigned higher authority) using the repository.
  3. Saves the result with ONE atomic repository call
     (apply_decision / apply_escalation).
  4. Returns a WorkflowResult that the frontend can simply display.

WHAT THIS FILE NEVER DOES
  * No AI: this module does not import ai_engine, so the AI can never
    approve, reject, escalate or submit anything. Only a human actor_id can.
  * No database code and no Streamlit code. It only talks to the
    `RequestRepository` interface defined in models/schemas.py.
  * It never trusts a role sent by the frontend. The role is always looked up
    with repo.get_user_role(actor_id).

STATE MACHINE (MVP, one optional escalation level)

    draft --submit--> submitted --approve--> approved        (final)
                        |  |  \\--reject---> rejected        (final)
                        |  \\--request_info--> info_requested --resubmit--> submitted
                        \\--escalate--> escalated --approve / reject--> final

    * Only the EMPLOYEE who created the request submits / resubmits it.
    * Only the request's ASSIGNED MANAGER approves, rejects, requests info
      or escalates it.
    * Only the ASSIGNED HIGHER AUTHORITY decides an escalated request, and
      that decision is final (approve or reject only).

ERROR POLICY
  The main functions (process_workflow, escalate_request) never raise for
  expected problems. Instead they return WorkflowResult(success=False,
  message="...") and NOTHING is saved. This includes database problems, so we
  never pretend a save worked.
  The small check functions (validate_transition, validate_escalation) raise
  WorkflowError subclasses, because they are building blocks.
  get_next_actions raises the repository's errors (for example when the
  request does not exist) because it returns a list, not a result.

SAMPLE USAGE
    result = process_workflow("REQ-1", WorkflowAction.APPROVE,
                              actor_id="mgr-1", repo=repo, comments="OK")
    result.success     # True
    result.new_status  # RequestStatus.APPROVED

    result = process_workflow("REQ-1", WorkflowAction.REJECT,
                              actor_id="mgr-1", repo=repo)
    result.success     # False
    result.message     # "A comment is required when the action is 'reject'."
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from pydantic import ValidationError

from models.schemas import (
    ApprovalDecision,
    Escalation,
    EscalationStatus,
    ProcurementRequest,
    RepositoryError,
    RequestNotFoundError,
    RequestRepository,
    RequestStatus,
    StateConflictError,
    UserNotFoundError,
    UserRole,
    WorkflowAction,
    WorkflowResult,
)


# ---------------------------------------------------------------------------
# 1. ERRORS used inside this module
# ---------------------------------------------------------------------------

class WorkflowError(Exception):
    """Base class: a business rule was broken. Nothing was saved."""


class InvalidTransitionError(WorkflowError):
    """The action is not allowed in the request's current status."""


class PermissionDeniedError(WorkflowError):
    """The actor is not allowed to do this (wrong role, owner or assignment)."""


# ---------------------------------------------------------------------------
# 2. THE RULES: (current status, action) -> new status
# ---------------------------------------------------------------------------
# Anything that is not in this table is forbidden. Approved and rejected
# requests have no entries at all, so they can never change again.

TRANSITIONS: Dict[Tuple[RequestStatus, WorkflowAction], RequestStatus] = {
    (RequestStatus.DRAFT, WorkflowAction.SUBMIT): RequestStatus.SUBMITTED,

    (RequestStatus.SUBMITTED, WorkflowAction.APPROVE): RequestStatus.APPROVED,
    (RequestStatus.SUBMITTED, WorkflowAction.REJECT): RequestStatus.REJECTED,
    (RequestStatus.SUBMITTED, WorkflowAction.REQUEST_INFO): RequestStatus.INFO_REQUESTED,
    (RequestStatus.SUBMITTED, WorkflowAction.ESCALATE): RequestStatus.ESCALATED,

    (RequestStatus.INFO_REQUESTED, WorkflowAction.RESUBMIT): RequestStatus.SUBMITTED,

    # The higher authority's decision is final: approve or reject only.
    (RequestStatus.ESCALATED, WorkflowAction.APPROVE): RequestStatus.APPROVED,
    (RequestStatus.ESCALATED, WorkflowAction.REJECT): RequestStatus.REJECTED,
}


def validate_transition(current_status: RequestStatus, action: WorkflowAction) -> RequestStatus:
    """
    Check that `action` is legal in `current_status` and return the new status.

    Args:
        current_status: the request's status right now.
        action: what somebody wants to do.
    Returns:
        The status the request will have after the action.
    Raises:
        InvalidTransitionError: if the action is not allowed.
    """
    new_status = TRANSITIONS.get((current_status, action))
    if new_status is None:
        raise InvalidTransitionError(
            f"The action '{action.value}' is not allowed while a request is "
            f"'{current_status.value}'."
        )
    return new_status


# ---------------------------------------------------------------------------
# 3. SMALL PRIVATE HELPERS
# ---------------------------------------------------------------------------

def _allowed_actions(status: RequestStatus) -> List[WorkflowAction]:
    """All actions the TABLE allows in this status (before checking the person)."""
    return [action for (state, action) in TRANSITIONS if state == status]


def _required_role(status: RequestStatus, action: WorkflowAction) -> UserRole:
    """Which role may perform `action` when the request is in `status`."""
    if action in (WorkflowAction.SUBMIT, WorkflowAction.RESUBMIT):
        return UserRole.EMPLOYEE
    if action in (WorkflowAction.ESCALATE, WorkflowAction.REQUEST_INFO):
        return UserRole.MANAGER
    # approve / reject:
    if status == RequestStatus.ESCALATED:
        return UserRole.HIGHER_AUTHORITY
    return UserRole.MANAGER


def _clean_text(text: Optional[str]) -> Optional[str]:
    """Strip spaces; turn empty text into None."""
    if text is None:
        return None
    text = text.strip()
    return text or None


def _failure(
    request_id: str, message: str, previous_status: Optional[RequestStatus] = None
) -> WorkflowResult:
    """
    Build a 'nothing happened' result.
    new_status stays None, which means "the request was not changed".
    """
    return WorkflowResult(
        request_id=request_id,
        success=False,
        previous_status=previous_status,
        new_status=None,
        message=message,
    )


def _failure_from_error(
    request_id: str, error: Exception, previous_status: Optional[RequestStatus]
) -> WorkflowResult:
    """Turn an exception into a friendly failed WorkflowResult."""
    if isinstance(error, StateConflictError):
        message = (
            "This request was changed by someone else or is no longer in the "
            f"expected state. Reload it and try again. Nothing was saved. ({error})"
        )
    elif isinstance(error, (RequestNotFoundError, UserNotFoundError)):
        message = f"Not found: {error}"
    elif isinstance(error, RepositoryError):
        message = f"The database reported a problem, so nothing was saved: {error}"
    elif isinstance(error, ValidationError):
        message = "Invalid data: " + "; ".join(e["msg"] for e in error.errors())
    else:  # WorkflowError and its subclasses
        message = str(error)
    return _failure(request_id, message, previous_status)


# ---------------------------------------------------------------------------
# 4. VERIFYING THE PERSON (role, ownership, assignment)
# ---------------------------------------------------------------------------

def validate_escalation(request_id: str, authority_id: str, repo: RequestRepository) -> Escalation:
    """
    Check that `authority_id` may decide this request's escalation.

    It checks that:
      * the request really has an escalation, and it belongs to THIS request;
      * the escalation is still pending (not already decided);
      * `authority_id` is the ASSIGNED authority of that escalation;
      * `authority_id` really has the HIGHER_AUTHORITY role (looked up in the
        database, never taken from the caller).

    Returns:
        The pending Escalation (so the caller can link the decision to it).
    Raises:
        WorkflowError / PermissionDeniedError if any check fails.
    """
    escalation = repo.get_escalation(request_id)

    if escalation is None:
        raise WorkflowError("This request has not been escalated.")
    if escalation.request_id != request_id:
        raise WorkflowError("The escalation found belongs to a different request.")
    if escalation.status != EscalationStatus.PENDING:
        raise WorkflowError("This escalation has already been decided.")
    if escalation.escalation_id is None:
        raise WorkflowError("The stored escalation has no ID (database problem).")
    if escalation.authority_id != authority_id:
        raise PermissionDeniedError("Only the higher authority assigned to this escalation can decide it.")
    if repo.get_user_role(authority_id) != UserRole.HIGHER_AUTHORITY:
        raise PermissionDeniedError("The assigned authority does not have the higher authority role.")

    return escalation


def _verify_actor(
    request_id: str,
    request: ProcurementRequest,
    action: WorkflowAction,
    actor_id: str,
    repo: RequestRepository,
) -> Tuple[UserRole, Optional[str]]:
    """
    Check that `actor_id` is really allowed to perform `action` on `request`.

    Returns:
        (verified_role, escalation_id)
        * verified_role is the role found in the database.
        * escalation_id is only set when a higher authority decides an
          escalated request; the decision must be linked to it.
    Raises:
        PermissionDeniedError / WorkflowError if the actor is not allowed.
    """
    # Step 1: the REAL role, from the database.
    real_role = repo.get_user_role(actor_id)
    required_role = _required_role(request.status, action)
    if real_role != required_role:
        raise PermissionDeniedError(
            f"The action '{action.value}' needs the role '{required_role.value}', "
            f"but this user is '{real_role.value}'."
        )

    # Step 2: the right PERSON for that role.
    escalation_id = None
    if action in (WorkflowAction.SUBMIT, WorkflowAction.RESUBMIT):
        # Only the employee who owns the request.
        if actor_id != request.requester_id:
            raise PermissionDeniedError("Only the employee who created this request can submit it.")
    elif request.status == RequestStatus.ESCALATED:
        # Only the assigned higher authority, and the escalation must be pending.
        escalation_id = validate_escalation(request_id, actor_id, repo).escalation_id
    else:
        # Only the manager assigned to this request.
        if request.assigned_manager_id is None:
            raise PermissionDeniedError("This request has no assigned manager.")
        if actor_id != request.assigned_manager_id:
            raise PermissionDeniedError("Only the manager assigned to this request can do this.")

    return real_role, escalation_id


def _check_can_escalate(
    request_id: str,
    request: ProcurementRequest,
    authority_id: str,
    actor_id: str,
    repo: RequestRepository,
) -> None:
    """All checks that must pass BEFORE a request is escalated. Raises on failure."""
    # 1. The status must allow it (only a 'submitted' request can be escalated).
    validate_transition(request.status, WorkflowAction.ESCALATE)

    # 2. The actor must be the assigned manager.
    _verify_actor(request_id, request, WorkflowAction.ESCALATE, actor_id, repo)

    # 3. MVP rule: only one escalation level, ever.
    if repo.get_escalation(request_id) is not None:
        raise WorkflowError("This request already has an escalation. Only one level is allowed.")

    # 4. The authority must be a different person with the real authority role.
    if authority_id == actor_id:
        raise WorkflowError("You cannot escalate a request to yourself.")
    if repo.get_user_role(authority_id) != UserRole.HIGHER_AUTHORITY:
        raise WorkflowError("The chosen person is not a higher authority.")


# ---------------------------------------------------------------------------
# 5. MAIN FUNCTIONS used by the frontend
# ---------------------------------------------------------------------------

def process_workflow(
    request_id: str,
    action: WorkflowAction,
    actor_id: str,
    repo: RequestRepository,
    comments: Optional[str] = None,
) -> WorkflowResult:
    """
    Perform one action on a request: submit, resubmit, approve, reject,
    request_info. (Use escalate_request() for escalating.)

    Args:
        request_id: the request to act on.
        action: a WorkflowAction.
        actor_id: the logged-in user performing the action. Their role is
            looked up in the repository; no role is accepted from the caller.
        repo: an object that implements RequestRepository.
        comments: required for 'reject' and 'request_info'; optional otherwise.

    Returns:
        WorkflowResult. If success is False, nothing was saved and `message`
        explains why. If True, `decision` is the saved ApprovalDecision.
    """
    previous_status: Optional[RequestStatus] = None
    try:
        # Escalating needs an authority and a reason, so it has its own function.
        if action == WorkflowAction.ESCALATE:
            raise WorkflowError("Use escalate_request() to escalate, because it needs an authority and a reason.")

        request = repo.get_request(request_id)
        previous_status = request.status

        # Is the action legal in this status?
        new_status = validate_transition(request.status, action)

        # Is this person allowed to do it? (real role + ownership/assignment)
        verified_role, escalation_id = _verify_actor(request_id, request, action, actor_id, repo)

        # Rejecting or asking for information needs an explanation.
        clean_comments = _clean_text(comments)
        if action in (WorkflowAction.REJECT, WorkflowAction.REQUEST_INFO) and clean_comments is None:
            raise WorkflowError(f"A comment is required when the action is '{action.value}'.")

        # Build the audit record. The role stored is the VERIFIED one.
        decision = ApprovalDecision(
            request_id=request_id,
            approver_id=actor_id,
            approver_role=verified_role,
            action=action,
            from_status=request.status,
            to_status=new_status,
            comments=clean_comments,
            escalation_id=escalation_id,
        )

        # ONE atomic call: status change + decision (+ escalation resolution).
        saved_decision = repo.apply_decision(decision)

    except (WorkflowError, RepositoryError, ValidationError) as error:
        return _failure_from_error(request_id, error, previous_status)

    return WorkflowResult(
        request_id=request_id,
        success=True,
        previous_status=previous_status,
        new_status=new_status,
        message=f"Request moved from '{previous_status.value}' to '{new_status.value}'.",
        decision=saved_decision,
    )


def escalate_request(
    request_id: str,
    authority_id: str,
    reason: str,
    actor_id: str,
    repo: RequestRepository,
) -> WorkflowResult:
    """
    A manager escalates a submitted request to ONE higher authority.

    Args:
        request_id: the request to escalate.
        authority_id: the higher authority who will make the final decision.
        reason: why it is escalated (at least 5 characters).
        actor_id: the logged-in manager. Must be the request's assigned manager.
        repo: an object that implements RequestRepository.

    Returns:
        WorkflowResult. If success is True, both `escalation` and `decision`
        are the saved records and the request is now 'escalated'.
    """
    previous_status: Optional[RequestStatus] = None
    try:
        request = repo.get_request(request_id)
        previous_status = request.status

        _check_can_escalate(request_id, request, authority_id, actor_id, repo)

        clean_reason = _clean_text(reason)
        if clean_reason is None or len(clean_reason) < 5:
            raise WorkflowError("A reason of at least 5 characters is required to escalate.")

        escalation = Escalation(
            request_id=request_id,
            escalated_by=actor_id,
            authority_id=authority_id,
            reason=clean_reason,
        )
        decision = ApprovalDecision(
            request_id=request_id,
            approver_id=actor_id,
            approver_role=UserRole.MANAGER,   # verified in _check_can_escalate
            action=WorkflowAction.ESCALATE,
            from_status=request.status,
            to_status=RequestStatus.ESCALATED,
            comments=clean_reason,
        )

        # ONE atomic call: status change + escalation + decision.
        saved_escalation, saved_decision = repo.apply_escalation(escalation, decision)

    except (WorkflowError, RepositoryError, ValidationError) as error:
        return _failure_from_error(request_id, error, previous_status)

    return WorkflowResult(
        request_id=request_id,
        success=True,
        previous_status=previous_status,
        new_status=RequestStatus.ESCALATED,
        message=f"Request escalated to '{authority_id}'.",
        decision=saved_decision,
        escalation=saved_escalation,
    )


def get_next_actions(request_id: str, actor_id: str, repo: RequestRepository) -> List[WorkflowAction]:
    """
    Which actions may THIS person take on this request right now?

    The frontend can use it to decide which buttons to show. It applies exactly
    the same checks as process_workflow / escalate_request, but never saves
    anything. An empty list means "no actions for you".

    Raises:
        RequestNotFoundError / UserNotFoundError (RepositoryError) if the
        request or the user does not exist.
    """
    request = repo.get_request(request_id)
    allowed: List[WorkflowAction] = []

    for action in _allowed_actions(request.status):
        try:
            _verify_actor(request_id, request, action, actor_id, repo)
            # Only one escalation per request, ever.
            if action == WorkflowAction.ESCALATE and repo.get_escalation(request_id) is not None:
                continue
        except WorkflowError:
            continue   # this person may not do this action
        allowed.append(action)

    return allowed

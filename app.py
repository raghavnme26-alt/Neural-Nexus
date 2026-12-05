"""FlowPilot multi-company procurement workspace (Streamlit entry point)."""
from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd
import streamlit as st
from dotenv import load_dotenv
from pydantic import ValidationError

from db.repository import SqliteRequestRepository
from db.tenancy import TenantRequestRepository
from models.schemas import Priority, ProcurementRequest, ProcurementRequestUpdate, RequestStatus, UserRole, WorkflowAction
from modules.ai_service import AIServiceError, FlowPilotAI
from modules.auth import AuthService
from modules.rbac import (
    AccessDeniedError, can_view_request, create_request, create_user, decide,
    add_company_department, edit_request, escalate, manage_user, resolve_principal,
    save_company_setting, save_policy, update_company_profile, upload_request_file,
    visible_requests,
)
from modules.workflow import get_next_actions

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DB_PATH = ROOT / os.getenv("FLOWPILOT_DB_PATH", "flowpilot.db")
st.set_page_config(page_title="FlowPilot", page_icon="◎", layout="wide")


@st.cache_resource
def store() -> SqliteRequestRepository:
    return SqliteRequestRepository(str(DB_PATH))


db = store()
auth = AuthService(db)
ai = FlowPilotAI(timeout=float(os.getenv("FLOWPILOT_AI_TIMEOUT", "20")))

st.markdown("""<style>
.block-container{max-width:1440px;padding-top:2rem}
[data-testid=stMetric]{background:#f8fafc;padding:16px;border-radius:12px;border:1px solid #e2e8f0}
.stButton>button{border-radius:9px}
</style>""", unsafe_allow_html=True)


def _auth_screen() -> None:
    st.title("◎ FlowPilot")
    st.caption("Private procurement and approval workspaces")
    login_tab, setup_tab = st.tabs(["Sign in", "Create a company workspace"])
    with login_tab:
        with st.form("login_form"):
            email = st.text_input("Work email")
            password = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign in", type="primary", use_container_width=True)
        if submitted:
            user = auth.login(email, password)
            if user:
                st.session_state["auth_user_id"] = user["user_id"]
                st.session_state["auth_company_id"] = user["company_id"]
                db.log_workspace_event(user["company_id"], user["user_id"], "user_signed_in")
                st.rerun()
            st.error("Email or password was not recognised, or the account is inactive.")
    with setup_tab:
        st.info("The first account becomes the workspace administrator. A department is created with the workspace.")
        with st.form("company_setup"):
            company = st.text_input("Company name")
            industry = st.selectbox("Industry", ["Manufacturing", "Construction", "Education", "Healthcare administration", "Technology", "Professional services", "Other"])
            size = st.selectbox("Company size", ["1–50", "51–250", "251–1,000", "1,001+"])
            department = st.text_input("First department", value="Operations")
            admin_name = st.text_input("Administrator name")
            email = st.text_input("Administrator work email")
            password = st.text_input("Password (12+ characters)", type="password")
            confirm = st.text_input("Confirm password", type="password")
            submitted = st.form_submit_button("Create workspace", type="primary", use_container_width=True)
        if submitted:
            if password != confirm:
                st.error("Passwords do not match.")
            else:
                try:
                    company_id, user_id = auth.register_company(company, industry, size, department, admin_name, email, password)
                    st.session_state["auth_user_id"] = user_id
                    st.session_state["auth_company_id"] = company_id
                    st.success("Workspace created. You are signed in as its administrator.")
                    st.rerun()
                except ValueError as exc:
                    st.error(f"Workspace could not be created: {exc}")
                except Exception:
                    st.error("Workspace could not be created because of an internal error. Please try again.")
    st.caption("Existing demo records, if present, are isolated in a separate Legacy demo workspace.")


if not st.session_state.get("auth_user_id") or not st.session_state.get("auth_company_id"):
    _auth_screen()
    st.stop()

user = auth.validate_session(st.session_state["auth_user_id"], st.session_state["auth_company_id"])
if not user:
    st.session_state.pop("auth_user_id", None)
    st.session_state.pop("auth_company_id", None)
    st.error("Your session is no longer active. Please sign in again.")
    st.stop()

company_id = user["company_id"]
company = db.get_company(company_id)
repo = TenantRequestRepository(db, company_id)
try:
    principal = resolve_principal(user["user_id"], repo)
except AccessDeniedError:
    st.session_state.pop("auth_user_id", None)
    st.session_state.pop("auth_company_id", None)
    st.error("Your account could not be verified. Please sign in again.")
    st.stop()

role = principal.role
settings = repo.get_company_settings()
departments = db.list_departments(company_id)
users = db.list_company_users(company_id)
managers = [u for u in users if u["role"] == UserRole.MANAGER.value and u["is_active"]]
authorities = [u for u in users if u["role"] == UserRole.HIGHER_AUTHORITY.value and u["is_active"]]
requests = visible_requests(principal, repo)

with st.sidebar:
    st.title("◎ FlowPilot")
    st.caption(f"{company['name']} · {company['industry']}")
    st.write(f"{user['name']} · {role.value.replace('_', ' ').title()}")
    if ai.demo_mode:
        st.warning("AI demo mode · no model configured", icon="ℹ️")
    else:
        st.success(f"AI provider · {os.getenv('FLOWPILOT_AI_MODEL', 'gpt-4o-mini')}", icon="●")
    nav = ["Overview", "My Requests"]
    if role == UserRole.EMPLOYEE:
        nav.append("Create Request")
    if role in (UserRole.MANAGER, UserRole.HIGHER_AUTHORITY, UserRole.ADMINISTRATOR):
        nav.append("Pending Approvals")
    nav.extend(["AI Assistant", "Company Documents"])
    if role in (UserRole.MANAGER, UserRole.ADMINISTRATOR, UserRole.HIGHER_AUTHORITY):
        nav.append("Reports and Analytics")
    if role == UserRole.ADMINISTRATOR:
        nav.extend(["User and Role Management", "Company Settings", "Workspace Audit"])
    page = st.radio("Navigation", nav, label_visibility="collapsed")
    if st.button("Sign out", use_container_width=True):
        db.log_workspace_event(company_id, user["user_id"], "user_signed_out")
        st.session_state.pop("auth_user_id", None)
        st.session_state.pop("auth_company_id", None)
        st.session_state.pop("ai_conversation_id", None)
        st.rerun()


def money(value, currency="INR"):
    return f"{currency} {value:,.2f}" if value is not None else "Not provided"


def show_request_detail(request_id: str, allow_action: bool = True) -> None:
    try:
        request = repo.get_request(request_id)
    except Exception:
        st.error("Request not found in this workspace.")
        return
    if not can_view_request(principal, request, repo):
        st.error("You do not have access to this request.")
        return
    st.subheader(request.title)
    left, right = st.columns([2, 1])
    with left:
        st.write(request.description)
        st.write(f"**Equipment:** {request.equipment_name} · **Category:** {request.category}")
        st.write(f"**Department:** {request.department} · **Quantity:** {request.quantity}")
        st.write(f"**Estimated cost:** {money(request.estimated_cost, request.currency)}")
        st.write(f"**Priority:** {request.priority.value.title()} · **Status:** {request.status.value.replace('_', ' ').title()}")
        st.write(f"**Specifications:** {request.specifications or 'Not provided'}")
        st.write(f"**Custom fields:** {request.custom_fields or 'None'}")
        st.write(f"**Business justification:** {request.justification or 'Not provided'}")
        st.write(f"**Required by:** {request.required_by_date or 'Not provided'}")
    with right:
        st.write(f"**Requester:** {request.requester_name or request.requester_id}")
        manager = next((u["name"] for u in users if u["user_id"] == request.assigned_manager_id), "Not assigned")
        st.write(f"**Assigned manager:** {manager}")
        st.write(f"**Request ID:** `{request.request_id}`")

    decisions = repo.get_decisions(request_id)
    with st.expander(f"Approval history ({len(decisions)})", expanded=True):
        if decisions:
            for decision in decisions:
                st.markdown(f"**{decision.action.value.replace('_', ' ').title()}** · {decision.approver_role.value.replace('_', ' ').title()} · {decision.decided_at:%Y-%m-%d %H:%M} UTC")
                if decision.comments:
                    st.caption(decision.comments)
        else:
            st.caption("No workflow actions recorded yet.")
    files = repo.list_request_files(request_id)
    with st.expander(f"Request documents ({len(files)})", expanded=False):
        for item in files:
            stored = repo.get_request_file(request_id, item["file_id"])
            st.download_button(f"Download {item['filename']}", data=stored["content"],
                               file_name=item["filename"], mime=item["content_type"],
                               key=f"download_{item['file_id']}")
        if request.requester_id == user["user_id"] and request.status in (RequestStatus.DRAFT, RequestStatus.INFO_REQUESTED):
            upload = st.file_uploader("Add a supporting file (PDF, Word or text; maximum 5 MB)",
                                      type=["pdf", "docx", "txt", "md"], key=f"request_file_{request_id}")
            if upload and st.button("Save supporting file", key=f"save_file_{request_id}"):
                try:
                    data = upload.getvalue()
                    if len(data) > 5_000_000:
                        raise ValueError("File exceeds the 5 MB limit.")
                    filename = Path(upload.name).name[:180]
                    ext = Path(filename).suffix.lower()
                    media = {".pdf":"application/pdf", ".docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".txt":"text/plain", ".md":"text/markdown"}[ext]
                    upload_request_file(principal, request_id, filename, media, data, repo)
                    st.success("Supporting file saved to this request.")
                    st.rerun()
                except (ValueError, AccessDeniedError) as exc:
                    st.error(f"File was not saved: {exc}")
                except Exception:
                    st.error("File was not saved because of an internal error.")
    audit = repo.get_audit_events(request_id)
    with st.expander("Audit events", expanded=False):
        st.dataframe(pd.DataFrame(audit), use_container_width=True, hide_index=True) if audit else st.caption("No audit events.")

    if role in (UserRole.MANAGER, UserRole.HIGHER_AUTHORITY):
        with st.expander("AI request analysis", expanded=False):
            if st.button("Analyze request", key=f"analyze_{request_id}"):
                try:
                    docs = ai.retrieve_company_documents(principal, repo, request.description + " " + request.title)
                    analysis = ai.analyze_request(principal, repo, request_id, docs)
                    st.session_state[f"analysis_{request_id}"] = analysis.model_dump()
                    st.session_state[f"analysis_sources_{request_id}"] = docs
                except AIServiceError as exc:
                    st.error(str(exc))
                except Exception:
                    st.error("Analysis could not be completed. The request remains unchanged.")
            if st.session_state.get(f"analysis_{request_id}"):
                st.json(st.session_state[f"analysis_{request_id}"])
                for source in st.session_state.get(f"analysis_sources_{request_id}", []):
                    st.caption(f"Source {source['source_id']} · {source['title']}: {source['snippet']}")
                st.caption("AI output is advisory. Verify facts against the request and cited company material.")

    if not allow_action:
        return
    actions = get_next_actions(request_id, user["user_id"], repo)
    if not actions:
        return
    st.markdown("#### Available workflow actions")
    if WorkflowAction.APPROVE in actions:
        with st.form(f"approve_{request_id}"):
            st.caption("Approving records a final human decision in the audit history.")
            confirm = st.checkbox("I have reviewed this request and approve it.", key=f"approve_check_{request_id}")
            submit = st.form_submit_button("Confirm approval", type="primary")
        if submit:
            if not confirm:
                st.error("Confirm the decision before submitting.")
            else:
                result = decide(principal, request_id, WorkflowAction.APPROVE, repo)
                st.success(result.message) if result.success else st.error(result.message)
                if result.success:
                    st.rerun()
    if WorkflowAction.REJECT in actions:
        with st.form(f"reject_{request_id}"):
            reason = st.text_area("Reason for rejection (required)", key=f"reject_reason_{request_id}")
            confirm = st.checkbox("I have reviewed this request and intend to reject it.", key=f"reject_check_{request_id}")
            submit = st.form_submit_button("Confirm rejection")
        if submit:
            if not confirm or not reason.strip():
                st.error("A reason and confirmation are required.")
            else:
                result = decide(principal, request_id, WorkflowAction.REJECT, repo, reason)
                st.success(result.message) if result.success else st.error(result.message)
                if result.success:
                    st.rerun()
    if WorkflowAction.REQUEST_INFO in actions:
        with st.form(f"info_{request_id}"):
            question = st.text_area("Information required from the requester", key=f"info_text_{request_id}")
            submit = st.form_submit_button("Request information")
        if submit:
            result = decide(principal, request_id, WorkflowAction.REQUEST_INFO, repo, question)
            st.success(result.message) if result.success else st.error(result.message)
            if result.success:
                st.rerun()
    if WorkflowAction.ESCALATE in actions and authorities:
        with st.form(f"escalate_{request_id}"):
            authority = st.selectbox("Higher authority", authorities, format_func=lambda u: f"{u['name']} · {u['job_title'] or 'Higher Authority'}", key=f"authority_{request_id}")
            reason = st.text_area("Escalation reason (at least 5 characters)", key=f"escalation_reason_{request_id}")
            confirm = st.checkbox("I confirm this escalation.", key=f"escalation_confirm_{request_id}")
            submit = st.form_submit_button("Escalate request")
        if submit:
            if not confirm:
                st.error("Confirm the escalation before submitting.")
            else:
                result = escalate(principal, request_id, authority["user_id"], reason, repo)
                st.success(result.message) if result.success else st.error(result.message)
                if result.success:
                    st.rerun()
    if WorkflowAction.SUBMIT in actions or WorkflowAction.RESUBMIT in actions:
        action = WorkflowAction.SUBMIT if WorkflowAction.SUBMIT in actions else WorkflowAction.RESUBMIT
        label = "Submit request" if action == WorkflowAction.SUBMIT else "Resubmit request"
        if st.button(label, key=f"submit_{request_id}", type="primary"):
            result = decide(principal, request_id, action, repo)
            st.success(result.message) if result.success else st.error(result.message)
            if result.success:
                st.rerun()


st.title(page)
if page == "Overview":
    st.caption(f"{company['name']} · {company['industry']} · Workspace data is tenant scoped")
    counts = {status: sum(r.status == status for r in requests) for status in RequestStatus}
    columns = st.columns(6)
    for col, (status, label) in zip(columns, [
        (RequestStatus.DRAFT, "Drafts"), (RequestStatus.SUBMITTED, "Pending"),
        (RequestStatus.INFO_REQUESTED, "Needs information"), (RequestStatus.ESCALATED, "Escalated"),
        (RequestStatus.APPROVED, "Approved"), (RequestStatus.REJECTED, "Rejected")]):
        col.metric(label, counts[status])
    recent = sorted(requests, key=lambda r: r.updated_at or r.created_at or date.min, reverse=True)[:10]
    st.subheader("Recent requests")
    if recent:
        st.dataframe(pd.DataFrame([{"ID": r.request_id, "Request": r.title, "Department": r.department,
                                   "Cost": money(r.estimated_cost, r.currency), "Status": r.status.value,
                                   "Priority": r.priority.value, "Updated": r.updated_at} for r in recent]),
                     use_container_width=True, hide_index=True)
    else:
        st.info("No requests are visible to your account yet.")

elif page == "My Requests":
    query = st.text_input("Search visible requests", placeholder="Search title, equipment, department")
    filtered = [r for r in requests if not query or query.lower() in f"{r.title} {r.equipment_name} {r.department}".lower()]
    if filtered:
        selected = st.selectbox("Select a request", filtered, format_func=lambda r: f"{r.request_id} · {r.title} · {r.status.value.replace('_', ' ').title()}")
        show_request_detail(selected.request_id)
        if selected.requester_id == user["user_id"] and selected.status in (RequestStatus.DRAFT, RequestStatus.INFO_REQUESTED):
            with st.expander("Edit this request"):
                with st.form(f"edit_{selected.request_id}"):
                    title = st.text_input("Title", selected.title)
                    description = st.text_area("Description", selected.description)
                    equipment = st.text_input("Equipment or service", selected.equipment_name)
                    quantity = st.number_input("Quantity", min_value=1, value=selected.quantity, step=1)
                    justification = st.text_area("Business justification", selected.justification or "")
                    submit = st.form_submit_button("Save changes")
                if submit:
                    try:
                        updated = ProcurementRequestUpdate(title=title, description=description,
                            equipment_name=equipment, quantity=int(quantity), justification=justification or None)
                        edit_request(principal, selected.request_id, updated, repo)
                        st.success("Changes saved.")
                        st.rerun()
                    except (ValueError, ValidationError, AccessDeniedError) as exc:
                        st.error(f"Changes were not saved: {exc}")
                    except Exception:
                        st.error("Changes were not saved because of an internal error.")
    else:
        st.info("No matching requests.")

elif page == "Create Request":
    st.caption("AI can suggest structured fields; review every value before saving. Only the normal workflow can submit the request.")
    with st.expander("Describe the need in your own words", expanded=True):
        natural_text = st.text_area("Natural-language request", key="intake_text", placeholder="We need a replacement pump for the production line…")
        if st.button("Extract request details", type="secondary"):
            try:
                draft = ai.extract_request(natural_text)
                st.session_state["intake_draft"] = draft.model_dump(mode="json")
                st.session_state["intake_confirmed"] = False
            except (ValueError, AIServiceError) as exc:
                st.error(f"Extraction failed: {exc}")
            except Exception:
                st.error("Extraction failed because of an internal error. No request was saved.")
        draft = st.session_state.get("intake_draft")
        if draft:
            st.info("Deterministic demo assistance; no language model was called." if draft.get("mode") == "demo" else "AI suggestions — review before use.")
            st.json(draft)
            st.session_state["intake_confirmed"] = st.checkbox("I reviewed these suggestions and will confirm the final values in the request form.", value=st.session_state.get("intake_confirmed", False), key="intake_review_confirm")
    custom_field_names = settings.get("custom_fields", [])
    categories = settings.get("request_categories", ["Procurement", "Equipment", "Services"])
    with st.form("create_request_form"):
        title = st.text_input("Request title", value=(draft or {}).get("equipment_name", "")[:200] if draft else "")
        description = st.text_area("Description", value=st.session_state.get("intake_text", "") if st.session_state.get("intake_confirmed") else "")
        c1, c2 = st.columns(2)
        category = c1.selectbox("Category", categories)
        department = c2.selectbox("Department", departments or [user.get("department") or "Operations"])
        equipment = st.text_input("Equipment or service", value=(draft or {}).get("equipment_name", "") if st.session_state.get("intake_confirmed") else "")
        quantity = st.number_input("Quantity", min_value=1, value=int((draft or {}).get("quantity") or 1), step=1)
        amount_text = st.text_input("Estimated total cost", value=str((draft or {}).get("estimated_cost") or ""))
        specifications = st.text_area("Technical specifications (one key: value per line)")
        justification = st.text_area("Business justification")
        delivery = st.date_input("Required by", value=None)
        priority = st.selectbox("Priority", list(Priority), format_func=lambda p: p.value.title())
        custom = {field: st.text_input(field) for field in custom_field_names}
        manager_id = user.get("manager_id")
        st.caption(f"Assigned manager: {next((u['name'] for u in users if u['user_id'] == manager_id), 'Not assigned — an administrator must assign a manager before submission.')}")
        draft_button = st.form_submit_button("Save draft")
        submit_button = st.form_submit_button("Create and submit", type="primary")
    if draft_button or submit_button:
        try:
            spec_data = {}
            for line in specifications.splitlines():
                if ":" in line:
                    key, val = line.split(":", 1)
                    if key.strip() and val.strip():
                        spec_data[key.strip()[:80]] = val.strip()[:300]
            amount = Decimal(amount_text.replace(",", "")) if amount_text.strip() else None
            request = ProcurementRequest(title=title, description=description,
                requester_id=user["user_id"], requester_name=user["name"], department=department,
                category=category, custom_fields={k: v for k, v in custom.items() if v.strip()},
                assigned_manager_id=manager_id, equipment_name=equipment or title,
                quantity=int(quantity), estimated_cost=amount, specifications=spec_data,
                currency=settings.get("currency", "INR"),
                justification=justification or None, required_by_date=delivery,
                priority=priority)
            saved = create_request(principal, request, repo)
            if submit_button:
                result = decide(principal, saved.request_id, WorkflowAction.SUBMIT, repo)
                if not result.success:
                    st.error(result.message)
                else:
                    st.success(f"Request submitted: {saved.request_id}")
            else:
                st.success(f"Draft saved: {saved.request_id}")
            st.rerun()
        except (ValidationError, ValueError, AccessDeniedError) as exc:
            st.error(f"Request was not saved: {exc}")
        except Exception:
            st.error("Request could not be saved. Check the form and workspace configuration.")

elif page == "Pending Approvals":
    if role == UserRole.MANAGER:
        pending = [r for r in requests if r.status == RequestStatus.SUBMITTED]
    elif role == UserRole.HIGHER_AUTHORITY:
        pending = [r for r in requests if r.status == RequestStatus.ESCALATED]
    else:
        pending = [r for r in requests if r.status in (RequestStatus.SUBMITTED, RequestStatus.ESCALATED)]
    st.metric("Requests awaiting your review", len(pending))
    query = st.text_input("Filter approvals", placeholder="Title, department, requester")
    pending = [r for r in pending if not query or query.lower() in f"{r.title} {r.department} {r.requester_name}".lower()]
    if pending:
        selected = st.selectbox("Choose a request", pending, format_func=lambda r: f"{r.request_id} · {r.title} · {money(r.estimated_cost, r.currency)}")
        show_request_detail(selected.request_id)
    else:
        st.success("No requests need your decision.")

elif page == "AI Assistant":
    st.caption("The assistant can retrieve only requests and company policies your account is allowed to see. Its advice never changes workflow state.")
    conversations = db.list_conversations(company_id, user["user_id"])
    labels = ["New conversation"] + [f"{c['title']} · {c['updated_at'][:16]}" for c in conversations]
    choice = st.selectbox("Conversation", labels)
    conversation_id = None if choice == labels[0] else conversations[labels.index(choice) - 1]["conversation_id"]
    if conversation_id:
        st.session_state["ai_conversation_id"] = conversation_id
        for message in db.conversation_history(company_id, user["user_id"], conversation_id):
            with st.chat_message(message["role"]):
                st.write(message["content"])
    with st.form("assistant_chat"):
        question = st.text_area("Ask about workflow, visible requests, or company policy", height=100)
        submit = st.form_submit_button("Send", type="primary")
    if submit and question.strip():
        try:
            docs = ai.retrieve_company_documents(principal, repo, question)
            history = db.conversation_history(company_id, user["user_id"], conversation_id) if conversation_id else []
            conv_id, _ = db.save_message(company_id, user["user_id"], "user", question[:3000], conversation_id)
            answer = ai.answer(principal, repo, question, history[-8:], docs)
            if docs:
                answer += "\n\nRetrieved company sources (role-authorized):\n" + "\n".join(
                    f"[{doc['source_id']}] {doc['title']}: {doc['snippet']}" for doc in docs)
            else:
                answer += "\n\nNo matching policy source was found in documents available to your role."
            db.save_message(company_id, user["user_id"], "assistant", answer[:8000], conv_id)
            st.session_state["ai_conversation_id"] = conv_id
            st.rerun()
        except AIServiceError as exc:
            st.error(str(exc))
        except Exception:
            st.error("The assistant could not answer. No workflow action was taken.")
    st.divider()
    st.subheader("Simplify a response")
    with st.form("simplifier"):
        source_text = st.text_area("Response, policy, technical note, or manager comment")
        style = st.selectbox("Style", ["simple", "professional", "technical", "summary", "key_points"],
                             format_func=lambda v: {"simple":"Simple language", "professional":"Professional", "technical":"Technical", "summary":"Short summary", "key_points":"Key points and required actions"}[v])
        simplify = st.form_submit_button("Simplify")
    if simplify and source_text.strip():
        try:
            st.write(ai.simplify(source_text, style))
            st.caption("Check the original wording for binding decisions or conditions. Critical numeric values are validated in model mode.")
        except AIServiceError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Simplification failed. The original text remains authoritative.")

elif page == "Company Documents":
    st.caption("Company policies are stored in this workspace and can be scoped by role.")
    docs = db.list_policies(company_id, role.value)
    if docs:
        for doc in docs:
            with st.expander(doc["title"]):
                st.write(doc["body"])
                st.caption(f"Source ID {doc['policy_id']} · {doc['created_at']}")
    else:
        st.info("No policies are available to your role yet.")
    if role == UserRole.ADMINISTRATOR:
        st.subheader("Add a policy document")
        file = st.file_uploader("Upload a text or Markdown policy (up to 1 MB)", type=["txt", "md"], key="policy_file")
        title = st.text_input("Policy title")
        roles = st.multiselect("Visible to roles", [r.value for r in UserRole], default=[r.value for r in UserRole])
        if file:
            if file.size > 1_000_000:
                st.error("File exceeds the 1 MB limit.")
            else:
                try:
                    body = file.getvalue().decode("utf-8")
                except UnicodeDecodeError:
                    st.error("Use UTF-8 encoded text or Markdown.")
                    body = ""
                if body and st.button("Store policy in this workspace"):
                    try:
                        policy_id = save_policy(principal, title or Path(file.name).stem, body, roles, repo, db)
                        st.success(f"Policy stored as {policy_id}.")
                        st.rerun()
                    except (ValueError, AccessDeniedError) as exc:
                        st.error(f"Policy not stored: {exc}")
                    except Exception:
                        st.error("Policy not stored because of an internal error.")

elif page == "Reports and Analytics":
    st.caption("All values come from requests visible to your account in this company workspace.")
    by_status = pd.DataFrame([{"Status": s.value, "Requests": sum(r.status == s for r in requests)} for s in RequestStatus])
    col1, col2 = st.columns(2)
    col1.bar_chart(by_status.set_index("Status"))
    departments_df = pd.DataFrame([{"Department": d, "Requests": sum(r.department == d for r in requests),
                                    "Value": float(sum((r.estimated_cost or Decimal(0)) for r in requests if r.department == d))} for d in departments])
    col2.dataframe(departments_df, use_container_width=True, hide_index=True)

elif page == "User and Role Management":
    st.caption("Job titles are descriptive. Workflow permissions come only from the selected fixed role.")
    st.dataframe(pd.DataFrame([{k: u[k] for k in ("name", "email", "role", "job_title", "department", "is_active")} for u in users]), use_container_width=True, hide_index=True)
    with st.expander("Create a workspace account"):
        with st.form("new_user"):
            name = st.text_input("Name")
            email = st.text_input("Work email")
            password = st.text_input("Temporary password (12+ characters)", type="password")
            role_value = st.selectbox("Role", [UserRole.EMPLOYEE, UserRole.MANAGER, UserRole.HIGHER_AUTHORITY], format_func=lambda r: r.value.replace("_", " ").title())
            job_title = st.text_input("Job title")
            department = st.selectbox("Department", departments)
            manager_options = [u for u in managers]
            manager = st.selectbox("Assigned manager (employees)", [None] + manager_options, format_func=lambda m: "None" if m is None else m["name"])
            submit = st.form_submit_button("Create account")
        if submit:
            try:
                create_user(principal, auth, name, email, password, role_value, department,
                            job_title, manager["user_id"] if manager else None, repo)
                st.success("Account created. Give the temporary password to the user through your approved channel.")
                st.rerun()
            except (ValueError, AccessDeniedError) as exc:
                st.error(f"Account was not created: {exc}")
            except Exception:
                st.error("Account was not created because of an internal error.")
    targets = [u for u in users if u["user_id"] != user["user_id"]]
    if targets:
        target = st.selectbox("Account to activate/deactivate", targets, format_func=lambda u: f"{u['name']} · {u['role']} · {'Active' if u['is_active'] else 'Inactive'}")
        activate = not bool(target["is_active"])
        if st.button("Activate account" if activate else "Deactivate account"):
            try:
                manage_user(principal, target["user_id"], activate, repo)
                st.success("Account status updated.")
                st.rerun()
            except AccessDeniedError as exc:
                st.error(f"Account was not changed: {exc}")
            except Exception:
                st.error("Account was not changed because of an internal error.")

elif page == "Company Settings":
    with st.form("company_profile"):
        company_name = st.text_input("Company name", company["name"])
        industry = st.text_input("Industry", company["industry"])
        company_size = st.selectbox("Company size", ["1–50", "51–250", "251–1,000", "1,001+"], index=["1–50", "51–250", "251–1,000", "1,001+"].index(company["company_size"]) if company["company_size"] in ["1–50", "51–250", "251–1,000", "1,001+"] else 0)
        save_profile = st.form_submit_button("Save company profile")
    if save_profile:
        try:
            update_company_profile(principal, company_name, industry, company_size, repo, db)
            st.success("Company profile updated.")
            st.rerun()
        except (ValueError, AccessDeniedError) as exc:
            st.error(f"Company profile was not saved: {exc}")
        except Exception:
            st.error("Company profile was not saved because of an internal error.")
    st.caption("Approval hierarchy is assigned per employee when an administrator creates the account. Job titles do not change permissions.")
    current_limit = settings.get("manager_approval_limit") or 0
    with st.form("workspace_settings"):
        limit = st.number_input("Manager approval limit (company currency)", min_value=0.0,
                                value=float(current_limit), step=1000.0)
        currency = st.selectbox("Company currency", ["INR", "USD", "EUR", "GBP"], index=["INR", "USD", "EUR", "GBP"].index(settings.get("currency", "INR")) if settings.get("currency", "INR") in ["INR", "USD", "EUR", "GBP"] else 0)
        categories_text = st.text_area("Request categories (one per line)", value="\n".join(settings.get("request_categories", ["Procurement", "Equipment", "Services"])))
        custom_text = st.text_area("Custom request fields (one label per line)", value="\n".join(settings.get("custom_fields", [])))
        departments_text = st.text_input("Add department")
        save = st.form_submit_button("Save workspace configuration")
    if save:
        try:
            save_company_setting(principal, "manager_approval_limit", limit if limit > 0 else None, repo, db)
            save_company_setting(principal, "currency", currency, repo, db)
            save_company_setting(principal, "request_categories", [x.strip() for x in categories_text.splitlines() if x.strip()][:30], repo, db)
            save_company_setting(principal, "custom_fields", [x.strip() for x in custom_text.splitlines() if x.strip()][:20], repo, db)
            if departments_text.strip():
                add_company_department(principal, departments_text, repo, db)
            st.success("Workspace settings saved. Requests above the configured limit require escalation; 0 means no limit.")
            st.rerun()
        except (ValueError, AccessDeniedError) as exc:
            st.error(f"Settings were not saved: {exc}")
        except Exception:
            st.error("Settings were not saved because of an internal error.")

elif page == "Workspace Audit":
    events = db.get_workspace_audit(company_id)
    st.dataframe(pd.DataFrame(events), use_container_width=True, hide_index=True) if events else st.info("No workspace administration events recorded yet.")

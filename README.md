# FlowPilot

FlowPilot is a local Streamlit procurement workflow workspace. The application now uses the existing Pydantic request models, SQLite repository, RBAC checks and deterministic workflow engine for request state changes. It supports separate company workspaces with a tenant-bound repository and a password-authenticated interface.

## Windows setup and start

Install Python 3.10 or newer, then run `setup.bat` once. It creates `.venv` and installs `requirements.txt`. Start with:

```bat
run.bat
```

The app binds only to `127.0.0.1:8501`; open <http://127.0.0.1:8501>. On Linux/macOS, `./run.sh` creates a virtual environment and starts the same local server. `init_db.py` creates or migrates `flowpilot.db` without creating a company or sample orders. The database is initialized automatically at app startup as well.

## First company and accounts

On first open, choose **Create a company workspace**. The first account becomes that workspace's administrator. The admin can add departments, configure categories/custom fields and approval limits, then create employee, manager and higher-authority accounts. Accounts are private to the workspace. Share a new user's temporary password through your approved channel; account email is not sent automatically.

Passwords are hashed with scrypt and salted. Sign-in uses the account email; the company ID is resolved from the stored account record and is never accepted from a browser form. Each authenticated rerun rechecks that the account remains active. Signing out clears the Streamlit session state.

## AI provider

Without an API key, FlowPilot remains usable and labels AI responses **Demo mode**. Demo behavior is deterministic and does not claim to be model-generated. For an OpenAI-compatible chat completions provider, copy `.env.example` to `.env` and set:

```dotenv
FLOWPILOT_AI_API_KEY=your-key
FLOWPILOT_AI_BASE_URL=https://api.openai.com/v1
FLOWPILOT_AI_MODEL=gpt-4o-mini
FLOWPILOT_AI_TIMEOUT=20
```

Restart FlowPilot after changing `.env`. The configured provider receives authorized request context, matching company policy excerpts, and chat history when needed for a response. Do not configure a remote provider if company policy prohibits sending those data to that provider. Keys remain on the server and must not be committed.

The AI assistant supports structured request extraction and analysis, policy/request Q&A, read-only tool calls, and response simplification. Retrieval tools independently revalidate the user and tenant. There are no AI tools for approvals, rejections, escalations, role changes or settings. A human action goes through RBAC and the workflow engine. Simplification checks that numeric tokens remain present; review the original when exact legal or business meaning matters.

## Workspaces and demo data

New company workspaces do not receive sample orders. A database from the earlier demo is migrated into an isolated `Legacy demo workspace` tenant, marked as demo, and excluded from normal company setup. To remove only that legacy tenant, run this from the project directory after backing up the database:

```powershell
python reset_demo_data.py --confirm
```

The script refuses to delete a tenant unless it is explicitly marked `is_demo=1` with the fixed legacy demo ID. It never targets regular workspaces.

## Main workflows

- Employees create drafts, optionally use AI extraction, edit and submit through RBAC.
- Managers review their assigned requests, approve, reject with a reason, request information, or escalate.
- Employees can edit and resubmit requests after an information request.
- Assigned higher authorities can decide escalations. The admin-configured manager approval limit blocks direct manager approval above the limit.
- Request status, decisions, comments and workspace administration events are persisted in SQLite.
- Request files (PDF, DOCX, TXT, MD) are stored in the tenant database up to 5 MB each. Company policies accept UTF-8 TXT/MD up to 1 MB and can be scoped to roles.
- Workspace configuration supports industry, departments, categories, custom fields, currency and a manager limit. Job titles do not determine permissions; the selected fixed role does.

## Database migrations

Schema creation and additive SQLite migrations run in `SqliteRequestRepository._init_schema`. Legacy unscoped records are tagged into the isolated demo workspace. Company IDs are persisted for users, requests, decisions, escalations, documents, request files, policies, activity/audit rows, and AI conversations/messages. The tenant adapter includes company filters in request and user reads/writes; its company ID comes from the authenticated user.

Back up `flowpilot.db` before upgrading or migrating an existing database. The schema is SQLite-specific and intended for one local app process.

## Tests

From the project root:

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

The tests cover the existing deterministic workflow/RBAC suite, password hashing/login, company isolation, policy and conversation scoping, file isolation, AI tool authorization, demo labeling, structured intake and simplification value preservation.

## Current scope and limitations

- The service is local-first and the startup scripts bind only to loopback. Do not expose Streamlit through a public tunnel.
- Account creation is admin-mediated; there is no email invitation service or password reset flow.
- The workflow supports one manager review and one optional escalation level. Additional job titles map to the four supported roles; arbitrary permission authoring and per-department workflow state machines are not implemented.
- Policy retrieval is role-filtered lexical matching over text/Markdown, not vector search. Request files are stored and retrievable but PDF/DOCX contents are not indexed for AI retrieval.
- Notifications are represented by role-specific pending queues and counts; no email or push notification integration is included.
- Company isolation, workflows and UI have automated coverage, but provider behavior against a live external AI account depends on credentials/provider support. No external key is included.
- This is an internal local application, not a security-reviewed multi-user production deployment. Keep the host private and use backups before migrations.

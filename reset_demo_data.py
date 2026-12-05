"""Remove only the isolated legacy demo tenant (never real company rows)."""
import argparse
from db.repository import SqliteRequestRepository

parser = argparse.ArgumentParser()
parser.add_argument("--confirm", action="store_true", help="Confirm deletion of CMP-LEGACY-DEMO only")
args = parser.parse_args()
repo = SqliteRequestRepository("flowpilot.db")
if not args.confirm:
    raise SystemExit("No data was removed. Add --confirm to remove only CMP-LEGACY-DEMO.")
with repo._tx() as conn:
    demo = conn.execute("SELECT is_demo FROM companies WHERE company_id='CMP-LEGACY-DEMO'").fetchone()
    if not demo or not demo["is_demo"]:
        raise SystemExit("Legacy demo tenant not found; no data was removed.")
    for table in ("conversation_messages", "conversations", "request_files", "decisions",
                  "escalations", "documents", "activity_log", "pins", "requests",
                  "policies", "departments", "workspace_audit", "users"):
        conn.execute(f"DELETE FROM {table} WHERE company_id='CMP-LEGACY-DEMO'")
    conn.execute("UPDATE users SET manager_id=NULL WHERE company_id='CMP-LEGACY-DEMO'")
    conn.execute("DELETE FROM companies WHERE company_id='CMP-LEGACY-DEMO' AND is_demo=1")
print("Removed the isolated legacy demo workspace. Company workspaces were not modified.")

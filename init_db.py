"""Create or migrate the local database without seeding company records."""
from pathlib import Path
from db.repository import SqliteRequestRepository

path = Path(__file__).with_name("flowpilot.db")
SqliteRequestRepository(str(path))
print(f"FlowPilot database ready: {path}")

import os
import sys
import tempfile

# mainmenu creates tables and runs migrations at import, so point it at a throwaway
# SQLite file before anything imports it. Never touches backend/spendsense.db.
_db_dir = tempfile.mkdtemp(prefix="spendsense-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_db_dir, 'test.db')}"
os.environ.setdefault("SECRET_KEY", "test-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

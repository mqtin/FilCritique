"""Copy the app's database to app.db, so dbt never touches the original.

    python copy_db.py [source] [destination]        default: ../data/filcritique.db app.db

Standard library only: on the server it runs outside the containers.
"""
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
source = Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent / "data" / "filcritique.db").resolve()
destination = Path(sys.argv[2] if len(sys.argv) > 2 else HERE / "app.db")

# written beside the destination, then moved over it: a failure leaves the last good copy
partial = destination.with_name(destination.name + ".partial")
partial.unlink(missing_ok=True)
src = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
dst = sqlite3.connect(partial)
try:
    src.backup(dst)  # consistent even while the app is writing
    dst.execute("PRAGMA journal_mode = DELETE")  # one plain file, no -wal beside it
    dst.execute("CREATE TABLE copy_info (copied_at TEXT NOT NULL)")  # dates the rows of source_quality_history
    dst.execute("INSERT INTO copy_info VALUES (?)", (datetime.now().isoformat(sep=" ", timespec="seconds"),))
    dst.commit()
finally:
    dst.close()
    src.close()
os.replace(partial, destination)

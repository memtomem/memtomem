"""Write the schema files from a store the Python package creates.

Usage: PYTHONPATH=packages/memtomem/src python native/crates/mm-store/schema/generate.py
"""

import asyncio
import sqlite3
import tempfile
from pathlib import Path

from memtomem.config import StorageConfig
from memtomem.storage.sqlite_backend import SqliteBackend

OUT = Path(__file__).parent


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "s.db"
        storage = SqliteBackend(StorageConfig(sqlite_path=str(path)), dimension=0)
        await storage.initialize()
        await storage.close()
        db = sqlite3.connect(path)
        rows = db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY rowid").fetchall()
        own = [
            (kind, name, sql)
            for kind, name, sql in rows
            if sql and not name.startswith(("chunks_fts_", "sqlite_"))
        ]
        ddl = "\n;;\n".join(sql for _, _, sql in own) + "\n"
        (OUT / "v3.sql").write_text(ddl, encoding="utf-8")
        lines = []
        for kind, name, _ in own:
            columns = [c[1] for c in db.execute(f"PRAGMA table_info({name})")]
            lines.append(f"{kind}\t{name}\t{','.join(columns) if kind == 'table' else ''}")
        (OUT / "v3.objects").write_text("\n".join(lines) + "\n", encoding="utf-8")
        for row in db.execute("SELECT key, value FROM _memtomem_meta"):
            print(row)


asyncio.run(main())

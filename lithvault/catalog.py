from contextlib import contextmanager
from pathlib import Path
import sqlite3


class Catalog:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.session(write=True) as db:
            db.executescript(Path(__file__).with_name('schema.sql').read_text())
            # 旧元数据目录没有内容摘要列；合成依据需要它，按需就地补列。
            columns = {row[1] for row in db.execute('PRAGMA table_info(versions)')}
            if 'content' not in columns:
                db.execute('ALTER TABLE versions ADD COLUMN content TEXT')

    @contextmanager
    def session(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


def records(rows):
    return [dict(row) for row in rows]

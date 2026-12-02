from contextlib import contextmanager
from pathlib import Path
import sqlite3


class Catalog:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.session(write=True) as db:
            db.executescript(Path(__file__).with_name('schema.sql').read_text())
            self._migrate(db)

    @staticmethod
    def _migrate(db):
        # 旧仓的 uploads 表缺少续传清单列时就地补齐，已有会话与块进度保留。
        columns = {row['name'] for row in db.execute('PRAGMA table_info(uploads)')}
        for name, declaration in (('size', 'INTEGER'), ('file_name', 'TEXT'),
                                  ('manifest', 'TEXT'), ('created_at', 'INTEGER')):
            if name not in columns:
                db.execute(f'ALTER TABLE uploads ADD COLUMN {name} {declaration}')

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

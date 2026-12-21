import os
import csv
import json
import logging
import sqlite3
import threading

from contextlib import contextmanager



class ArtworkStorage:
    '''
    基于 SQLite 的作品元数据与同步记录存储层（线程安全，支持 WAL 模式与旧文件自动迁移）。
    '''
    def __init__(
            self,
            db_path: str,
            legacy_metadata_file_path: str = None,
            legacy_records_file_path: str = None,
        ):
        self.DB_PATH = db_path
        self.LEGACY_METADATA_FILE_PATH = legacy_metadata_file_path
        self.LEGACY_RECORDS_FILE_PATH = legacy_records_file_path
        self._lock = threading.RLock()
        self.logger = logging.getLogger('Pixar2Tele')

        db_dir = os.path.dirname(os.path.abspath(self.DB_PATH))
        os.makedirs(db_dir, exist_ok=True)

        self.initDatabase()
        self.migrateFromLegacy()


    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            with conn: yield conn
        finally: conn.close()


    def initDatabase(self):
        with self._lock, self._connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS artworks (
                    sync_no INTEGER NOT NULL UNIQUE,
                    id TEXT PRIMARY KEY,
                    existence INTEGER NOT NULL,
                    meta_json TEXT NOT NULL
                )
            ''')


    def migrateFromLegacy(self) -> int:
        '''
        当数据库为空且检测到旧版 `metadata.json` / `records.csv` 时，自动导入数据并保留原文件作备份。
        '''
        with self._lock:
            if self.countArtworks() > 0: return 0

            has_meta = bool(self.LEGACY_METADATA_FILE_PATH and os.path.exists(self.LEGACY_METADATA_FILE_PATH))
            has_records = bool(self.LEGACY_RECORDS_FILE_PATH and os.path.exists(self.LEGACY_RECORDS_FILE_PATH))
            if not has_meta and not has_records: return 0

            meta_dict: dict[str, dict] = dict()
            if has_meta:
                with open(self.LEGACY_METADATA_FILE_PATH, 'rt', encoding='utf-8') as f:
                    meta_dict = json.load(f)

            rows_to_insert = []
            seen_ids = set()
            max_sync_no = 0

            if has_records:
                with open(self.LEGACY_RECORDS_FILE_PATH, 'rt', newline='', encoding='utf-8') as f:
                    for row in csv.DictReader(f):
                        artwork_id = str(row['id'])
                        sync_no = int(row['syncNo'])
                        existence = (str(row['existence']).strip().lower() == 'true')
                        meta = dict(meta_dict.get(artwork_id, dict()))
                        meta['id'] = artwork_id
                        meta['existence'] = existence
                        rows_to_insert.append((
                            sync_no,
                            artwork_id,
                            1 if existence else 0,
                            json.dumps(meta, ensure_ascii=False),
                        ))
                        seen_ids.add(artwork_id)
                        if sync_no > max_sync_no: max_sync_no = sync_no

            # 兜底迁移仅存在于 metadata.json 但未出现在 records.csv 的记录
            for artwork_id, meta in meta_dict.items():
                artwork_id_str = str(artwork_id)
                if artwork_id_str in seen_ids: continue
                max_sync_no += 1
                meta_copy = dict(meta)
                meta_copy['id'] = artwork_id_str
                existence = bool(meta_copy.get('existence', True))
                meta_copy['existence'] = existence
                rows_to_insert.append((
                    max_sync_no,
                    artwork_id_str,
                    1 if existence else 0,
                    json.dumps(meta_copy, ensure_ascii=False),
                ))

            if not rows_to_insert: return 0

            with self._connect() as conn:
                conn.executemany(
                    'INSERT INTO artworks (sync_no, id, existence, meta_json) VALUES (?, ?, ?, ?)',
                    rows_to_insert,
                )

            self.logger.info(
                f"[数据迁移] 已从旧数据文件迁移 {len(rows_to_insert)} 条作品记录至 "
                f"SQLite 数据库：{self.DB_PATH}（原文件已保留作备份）。"
            )
            return len(rows_to_insert)


    def countArtworks(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute('SELECT COUNT(*) AS cnt FROM artworks').fetchone()
            return int(row['cnt'])


    def isRecorded(self, artwork_id: str | int) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                'SELECT 1 FROM artworks WHERE id = ? LIMIT 1',
                (str(artwork_id),),
            ).fetchone()
            return row is not None


    def getNextSyncNo(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute('SELECT COALESCE(MAX(sync_no), 0) + 1 AS next_no FROM artworks').fetchone()
            return int(row['next_no'])


    def getSyncNo(self, artwork_id: str | int) -> int | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                'SELECT sync_no FROM artworks WHERE id = ?',
                (str(artwork_id),),
            ).fetchone()
            return int(row['sync_no']) if row is not None else None


    def getArtwork(self, artwork_id: str | int) -> tuple[int, dict] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                'SELECT sync_no, meta_json FROM artworks WHERE id = ?',
                (str(artwork_id),),
            ).fetchone()
            if row is None: return None
            return int(row['sync_no']), json.loads(row['meta_json'])


    def getAllRecords(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                'SELECT sync_no, id, existence FROM artworks ORDER BY sync_no ASC'
            ).fetchall()
            return [
                {'syncNo': int(row['sync_no']), 'id': str(row['id']), 'existence': bool(row['existence'])}
                for row in rows
            ]


    def getAllMeta(self) -> dict[str, dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                'SELECT id, meta_json FROM artworks ORDER BY sync_no ASC'
            ).fetchall()
            return {str(row['id']): json.loads(row['meta_json']) for row in rows}


    def insertArtwork(self, artwork_info: dict, sync_no: int = None) -> int:
        with self._lock, self._connect() as conn:
            if sync_no is None:
                row = conn.execute(
                    'SELECT COALESCE(MAX(sync_no), 0) + 1 AS next_no FROM artworks'
                ).fetchone()
                sync_no = int(row['next_no'])
            artwork_id = str(artwork_info['id'])
            existence = bool(artwork_info.get('existence', True))
            conn.execute(
                'INSERT INTO artworks (sync_no, id, existence, meta_json) VALUES (?, ?, ?, ?)',
                (sync_no, artwork_id, 1 if existence else 0, json.dumps(artwork_info, ensure_ascii=False)),
            )
            return sync_no


    def updateArtwork(self, artwork_info: dict, update_existence: bool = False):
        artwork_id = str(artwork_info['id'])
        meta_json = json.dumps(artwork_info, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            if update_existence:
                existence = 1 if bool(artwork_info.get('existence', True)) else 0
                conn.execute(
                    'UPDATE artworks SET existence = ?, meta_json = ? WHERE id = ?',
                    (existence, meta_json, artwork_id),
                )
            else:
                conn.execute(
                    'UPDATE artworks SET meta_json = ? WHERE id = ?',
                    (meta_json, artwork_id),
                )


    def updateExistence(self, artwork_id: str | int, existence: bool) -> tuple[int, dict] | None:
        artwork_id_str = str(artwork_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                'SELECT sync_no, meta_json FROM artworks WHERE id = ?',
                (artwork_id_str,),
            ).fetchone()
            if row is None: return None
            sync_no = int(row['sync_no'])
            meta = json.loads(row['meta_json'])
            meta['existence'] = bool(existence)
            conn.execute(
                'UPDATE artworks SET existence = ?, meta_json = ? WHERE id = ?',
                (1 if existence else 0, json.dumps(meta, ensure_ascii=False), artwork_id_str),
            )
            return sync_no, meta

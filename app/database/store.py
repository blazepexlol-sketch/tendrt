from contextlib import contextmanager
from collections import Counter
from threading import Lock
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sqlite3

from app.core.models import HistoricalContract, Notice, Offer, utcnow
from app.core.settings import DATA


def digest(data: bytes | str) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


class Store:
    def __init__(self, base: Path = DATA):
        self.count_lock = Lock()
        self.counts = Counter()
        self.base = base
        self.base.mkdir(parents=True, exist_ok=True)
        self.blobs = base / "documents"
        self.blobs.mkdir(exist_ok=True)
        self.path = base / "scanner.sqlite3"
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS notices (
                    number TEXT PRIMARY KEY, payload TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    result TEXT, state TEXT DEFAULT 'queued', error TEXT, favorite INTEGER DEFAULT 0,
                    excluded INTEGER DEFAULT 0, origin TEXT NOT NULL, updated TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS queue_state ON notices(state, excluded, updated);
                CREATE TABLE IF NOT EXISTS history (
                    number TEXT, fingerprint TEXT, version TEXT, payload TEXT,
                    PRIMARY KEY(number, fingerprint)
                );
                CREATE TABLE IF NOT EXISTS offers (
                    number TEXT, offer_key TEXT, payload TEXT, PRIMARY KEY(number, offer_key)
                );
                CREATE TABLE IF NOT EXISTS documents (
                    number TEXT, ref TEXT, sha TEXT, name TEXT, mime TEXT, etag TEXT, modified TEXT,
                    revision TEXT, checked TEXT, error TEXT, PRIMARY KEY(number, ref)
                );
                CREATE TABLE IF NOT EXISTS cache (
                    namespace TEXT, key TEXT, payload TEXT, expires TEXT, PRIMARY KEY(namespace,key)
                );
                CREATE TABLE IF NOT EXISTS sources (
                    name TEXT PRIMARY KEY, state TEXT, message TEXT, checked TEXT
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY, started TEXT, ended TEXT, state TEXT, progress TEXT
                );
                CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS search_usage (
                    provider TEXT, day TEXT, requests INTEGER, PRIMARY KEY(provider, day));
                CREATE TABLE IF NOT EXISTS skipped_notices (
                    number TEXT PRIMARY KEY, reason TEXT NOT NULL, checked TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS historical (number TEXT PRIMARY KEY, payload TEXT);
                CREATE TABLE IF NOT EXISTS llm_usage (
                    id INTEGER PRIMARY KEY, day TEXT, input INTEGER, output INTEGER, usd TEXT
                );
                CREATE TABLE IF NOT EXISTS manual_checks (
                    number TEXT NOT NULL, check_key TEXT NOT NULL, decision TEXT NOT NULL,
                    PRIMARY KEY(number, check_key)
                );
                CREATE TABLE IF NOT EXISTS search_events (
                    id INTEGER PRIMARY KEY, number TEXT NOT NULL, stage TEXT NOT NULL,
                    position TEXT, note TEXT NOT NULL, created TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS search_events_number ON search_events(number, id);
                CREATE TABLE IF NOT EXISTS notifications (
                    number TEXT PRIMARY KEY, fingerprint TEXT, sent TEXT
                );
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def count(self, name):
        with self.count_lock:
            self.counts[name] += 1

    def counters(self):
        with self.count_lock:
            return self.counts.copy()

    def skip(self, number, reason):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO skipped_notices VALUES(?,?,?)",
                       (number, reason, utcnow().isoformat()))

    def reserve_search(self, provider, day, limit):
        with self.db() as db:
            cursor = db.execute("""INSERT INTO search_usage VALUES(?,?,1)
                ON CONFLICT(provider,day) DO UPDATE SET requests=requests+1
                WHERE requests < ?""", (provider, day, limit))
            return cursor.rowcount == 1

    def recover(self):
        with self.db() as db:
            db.execute("UPDATE notices SET state='queued' WHERE state='working'")
            db.execute("UPDATE runs SET state='interrupted', ended=? WHERE state='working'", (utcnow().isoformat(),))

    def put_notice(self, notice: Notice, origin: str, force: bool = False):
        payload = notice.model_dump_json()
        core = notice.model_dump(mode="json", exclude={"checked_at"})
        def strip_dates(value):
            if isinstance(value, dict):
                return {k: strip_dates(v) for k, v in value.items() if k != "observed_at"}
            if isinstance(value, list):
                return [strip_dates(v) for v in value]
            return value
        key = digest(json.dumps(strip_dates(core), sort_keys=True, ensure_ascii=False))
        stamp = utcnow().isoformat()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT fingerprint,origin,state,payload FROM notices WHERE number=?", (notice.number,)).fetchone()
            if old and not force:
                previous = Notice.model_validate_json(old["payload"])
                if previous.updated_at and notice.updated_at and previous.updated_at > notice.updated_at:
                    return False
                if old["origin"] == "manual" and origin.startswith("eis") and previous.positions_complete:
                    return False
            changed = not old or old["fingerprint"] != key
            if changed:
                db.execute("INSERT OR IGNORE INTO history VALUES(?,?,?,?)", (notice.number, key, stamp, payload))
            db.execute("""
                INSERT INTO notices(number,payload,fingerprint,origin,updated) VALUES(?,?,?,?,?)
                ON CONFLICT(number) DO UPDATE SET payload=excluded.payload, fingerprint=excluded.fingerprint,
                    origin=excluded.origin,
                    updated=CASE WHEN notices.fingerprint<>excluded.fingerprint THEN excluded.updated ELSE notices.updated END,
                    result=CASE WHEN notices.fingerprint<>excluded.fingerprint THEN NULL ELSE notices.result END,
                    state=CASE WHEN notices.fingerprint<>excluded.fingerprint THEN 'queued' ELSE notices.state END
            """, (notice.number, payload, key, origin, stamp))
            return changed

    def rows(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM notices ORDER BY updated DESC")]

    def row(self, number):
        with self.db() as db:
            row = db.execute("SELECT * FROM notices WHERE number=?", (number,)).fetchone()
            return dict(row) if row else None

    def history(self, number):
        with self.db() as db:
            return [dict(row) for row in db.execute(
                "SELECT version,payload FROM history WHERE number=? ORDER BY version DESC", (number,))]

    def update_flag(self, number, field):
        if field not in {"favorite", "excluded"}:
            raise ValueError(field)
        with self.db() as db:
            db.execute(f"UPDATE notices SET {field}=1-{field} WHERE number=?", (number,))

    def enqueue(self, number=None):
        with self.db() as db:
            if number is None:
                db.execute("UPDATE notices SET state='queued' WHERE excluded=0 AND state<>'working'")
            else:
                db.execute("UPDATE notices SET state='queued' WHERE number=? AND state<>'working'", (number,))

    def has_queue(self):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM notices WHERE state='queued' AND excluded=0 LIMIT 1").fetchone())

    def enable_automatic_search(self):
        with self.db() as db:
            changed = db.execute("INSERT OR IGNORE INTO migrations VALUES('auto_suppliers_v1')")
            if changed.rowcount:
                db.execute("""UPDATE notices SET state='queued' WHERE state='done' AND excluded=0
                    AND json_extract(result,'$.status') NOT IN ('expired','excluded')
                    AND julianday(json_extract(payload,'$.deadline'))>julianday('now')
                    AND json_extract(payload,'$.goods_only')=1""")

    def enqueue_due(self, hours):
        now = utcnow()
        with self.db() as db:
            db.execute("""
                UPDATE notices SET state='queued' WHERE excluded=0 AND state IN ('error','done')
                AND (json_extract(payload,'$.deadline') IS NULL OR julianday(json_extract(payload,'$.deadline'))>julianday(?))
                AND (state='error' OR json_extract(result,'$.status') NOT IN ('excluded','expired'))
                AND julianday(updated)<=julianday(CASE WHEN state='error' THEN ?
                        WHEN EXISTS(SELECT 1 FROM search_events e WHERE e.id=(
                            SELECT max(id) FROM search_events WHERE number=notices.number)
                            AND e.stage='deferred') THEN ? ELSE ? END)
            """, (now.isoformat(), (now-timedelta(minutes=15)).isoformat(), (now-timedelta(hours=1)).isoformat(),
                  (now-timedelta(hours=hours)).isoformat()))

    def claim(self, number=None, busy=()):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in busy) or "NULL"
            skip = f"AND number NOT IN ({placeholders})" if busy else ""
            row = db.execute(f"""
                SELECT * FROM notices WHERE state='queued' AND excluded=0
                AND (? IS NULL OR number=?) {skip}
                ORDER BY CASE WHEN julianday(updated)<julianday('now','-1 day') THEN 0 ELSE 1 END,
                         CASE WHEN json_extract(payload, '$.goods_only')=1
                                   AND json_array_length(payload, '$.positions')>0 THEN 0 ELSE 1 END,
                         json_array_length(payload, '$.positions') ASC,
                         CASE WHEN EXISTS(SELECT 1 FROM offers WHERE offers.number=notices.number) THEN 0 ELSE 1 END,
                         CASE WHEN julianday(json_extract(payload,'$.deadline'))>julianday('now','+2 days') THEN 0 ELSE 1 END,
                         updated ASC LIMIT 1
            """, (number, number, *busy)).fetchone()
            if row:
                db.execute("UPDATE notices SET state='working' WHERE number=?", (row["number"],))
            return dict(row) if row else None

    def finish(self, row, result, error=None):
        with self.db() as db:
            db.execute("""
                UPDATE notices SET state=?,result=?,error=?,updated=? WHERE number=? AND fingerprint=? AND state='working'
            """, ("error" if error else "done", json.dumps(result, ensure_ascii=False), error, utcnow().isoformat(),
                  row["number"], row["fingerprint"]))

    def record_search_event(self, number, stage, note, position=None):
        with self.db() as db:
            db.execute("INSERT INTO search_events(number,stage,position,note,created) VALUES(?,?,?,?,?)",
                       (number, stage, position, note, utcnow().isoformat()))

    def search_events(self, number=None, limit=60):
        with self.db() as db:
            if number:
                rows = db.execute("SELECT * FROM search_events WHERE number=? ORDER BY id DESC LIMIT ?",
                                  (number, limit))
            else:
                rows = db.execute("SELECT * FROM search_events ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(row) for row in rows]

    def manual_checks(self, number):
        with self.db() as db:
            return dict(db.execute("SELECT check_key, decision FROM manual_checks WHERE number=?", (number,)))

    def set_manual_check(self, number, check_key, decision):
        with self.db() as db:
            if decision == "reset":
                db.execute("DELETE FROM manual_checks WHERE number=? AND check_key=?", (number, check_key))
            else:
                db.execute("INSERT OR REPLACE INTO manual_checks VALUES(?,?,?)", (number, check_key, decision))
            db.execute("UPDATE notices SET state='queued' WHERE number=? AND excluded=0", (number,))

    def put_offers(self, number: str, offers: list[Offer]):
        changed = False
        with self.db() as db:
            for offer in offers:
                key = digest(f"{offer.url}|{offer.position_key}|{offer.sku}|{offer.supplier}")
                updated = db.execute("""INSERT INTO offers VALUES(?,?,?)
                    ON CONFLICT(number,offer_key) DO UPDATE SET payload=excluded.payload
                    WHERE offers.payload<>excluded.payload""", (number, key, offer.model_dump_json()))
                changed |= bool(updated.rowcount)
        return changed

    def offers(self, number):
        with self.db() as db:
            return [Offer.model_validate_json(row[0]) for row in db.execute(
                "SELECT payload FROM offers WHERE number=?", (number,))]

    def put_contracts(self, contracts):
        with self.db() as db:
            db.executemany("INSERT OR REPLACE INTO historical VALUES(?,?)",
                           [(item.number, item.model_dump_json()) for item in contracts])

    def contracts(self):
        with self.db() as db:
            return [HistoricalContract.model_validate_json(row[0]) for row in db.execute("SELECT payload FROM historical")]

    def set_source(self, name, state, message, *, resume=False):
        with self.db() as db:
            db.execute("""INSERT INTO sources VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                          state=excluded.state,message=excluded.message,checked=excluded.checked
                          WHERE ? OR sources.state<>'paused' OR excluded.state NOT IN ('ok','partial','error')""",
                       (name, state, message, utcnow().isoformat(), resume))

    def sources(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM sources ORDER BY name")]

    def paused(self, name):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM sources WHERE name=? AND state='paused'", (name,)).fetchone())

    def cache_get(self, namespace, key):
        with self.db() as db:
            row = db.execute("SELECT payload FROM cache WHERE namespace=? AND key=? AND expires>?",
                             (namespace, key, utcnow().isoformat())).fetchone()
            self.count("cache_hits" if row else "cache_misses")
            return json.loads(row[0]) if row else None

    def cache_delete(self, namespace):
        with self.db() as db:
            db.execute("DELETE FROM cache WHERE namespace=?", (namespace,))

    def cache_put(self, namespace, key, value, hours):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?)", (
                namespace, key, json.dumps(value, ensure_ascii=False), (utcnow() + timedelta(hours=hours)).isoformat()))

    def save_blob(self, data):
        sha = digest(data)
        path = self.blobs / sha
        if not path.exists():
            import tempfile
            with tempfile.NamedTemporaryFile(dir=self.blobs, delete=False) as handle:
                handle.write(data)
            Path(handle.name).replace(path)
        return sha

    def document(self, number, ref):
        with self.db() as db:
            row = db.execute("SELECT * FROM documents WHERE number=? AND ref=?", (number, ref)).fetchone()
            return dict(row) if row else None

    def documents(self, number):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM documents WHERE number=?", (number,))]

    def put_document(self, number, ref, sha, name, mime=None, etag=None, modified=None, revision=None, error=None):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO documents VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (number, ref, sha, name, mime, etag, modified, revision, utcnow().isoformat(), error))

    def start_run(self):
        with self.db() as db:
            return db.execute("INSERT INTO runs(started,state,progress) VALUES(?,'working','{}')",
                              (utcnow().isoformat(),)).lastrowid

    def progress(self, run, info, state="working"):
        with self.db() as db:
            db.execute("UPDATE runs SET progress=?, state=?, ended=? WHERE id=?",
                       (json.dumps(info, ensure_ascii=False), state, utcnow().isoformat() if state != "working" else None, run))

    def last_collection(self):
        with self.db() as db:
            row = db.execute("""SELECT ended FROM runs WHERE ended IS NOT NULL AND
                (json_extract(progress,'$.acquire')=1 OR json_extract(progress,'$.sources_ok') IS NOT NULL)
                ORDER BY id DESC LIMIT 1""").fetchone()
            return row[0] if row else None

    def last_run(self):
        with self.db() as db:
            row = db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                return None
            result = dict(row)
            result["progress"] = json.loads(result["progress"])
            return result

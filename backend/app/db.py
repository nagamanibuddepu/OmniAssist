import base64
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterable

import httpx

from .config import settings

_http_lock = threading.Lock()
_http_client: httpx.Client | None = None


def _get_http_client() -> httpx.Client:
    global _http_client
    with _http_lock:
        if _http_client is None or _http_client.is_closed:
            _http_client = httpx.Client(
                timeout=20.0,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return _http_client


def _turso_pipeline_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"):]
    elif url.startswith("ws://"):
        url = "http://" + url[len("ws://"):]
    elif url.startswith("wss://"):
        url = "https://" + url[len("wss://"):]
    return f"{url}/v2/pipeline"


def _encode_arg(value: Any) -> dict[str, Any]:
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii")}
    return {"type": "text", "value": str(value)}


def _decode_cell(cell: dict[str, Any]) -> Any:
    cell_type = cell.get("type")
    if cell_type == "null":
        return None
    if cell_type == "integer":
        return int(cell["value"])
    if cell_type == "float":
        return float(cell["value"])
    if cell_type == "blob":
        return base64.b64decode(cell["base64"])
    return cell.get("value")


def _turso_error(error_obj: dict[str, Any]) -> sqlite3.Error:
    message = str(error_obj.get("message") or "Turso query error")
    if any(
        marker in message
        for marker in (
            "UNIQUE constraint failed",
            "FOREIGN KEY constraint failed",
            "CHECK constraint failed",
            "NOT NULL constraint failed",
        )
    ):
        return sqlite3.IntegrityError(message)
    return sqlite3.OperationalError(message)


def _split_sql(script: str) -> list[str]:
    statements: list[str] = []
    buf: list[str] = []
    in_quote = False
    in_comment = False
    i = 0
    length = len(script)
    while i < length:
        ch = script[i]
        if in_comment:
            if ch == "\n":
                in_comment = False
                buf.append(ch)
            i += 1
            continue
        if not in_quote and ch == "-" and i + 1 < length and script[i + 1] == "-":
            in_comment = True
            i += 2
            continue
        if ch == "'":
            buf.append(ch)
            if in_quote and i + 1 < length and script[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            in_quote = not in_quote
            i += 1
            continue
        if ch == ";" and not in_quote:
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


class TursoRow:
    """Row wrapper matching sqlite3.Row indexing and dict(row) conversion."""

    def __init__(self, columns: tuple[str, ...], values: tuple[Any, ...]):
        self._columns = columns
        self._values = values
        self._by_name = dict(zip(columns, values))

    def keys(self) -> tuple[str, ...]:
        return self._columns

    def __getitem__(self, key: str | int | slice):
        if isinstance(key, str):
            return self._by_name[key]
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"TursoRow({self._by_name!r})"


class TursoCursor:
    """Cursor wrapper over a single Turso HTTP pipeline execute result."""

    def __init__(self, rows: list[TursoRow], rowcount: int):
        self._rows = rows
        self._index = 0
        self.rowcount = rowcount

    def fetchone(self) -> TursoRow | None:
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self) -> list[TursoRow]:
        rest = self._rows[self._index:]
        self._index = len(self._rows)
        return rest

    def __iter__(self):
        return iter(self._rows[self._index:])


class TursoConnection:
    """Synchronous DB connection backed by Turso's Hrana v2 HTTP pipeline API."""

    def __init__(self, url: str, auth_token: str, transactional: bool = False):
        self._stream_url = _turso_pipeline_url(url)
        self._token = auth_token.strip()
        self._transactional = transactional
        self._baton: str | None = None
        self._in_tx = False
        self._foreign_keys_set = False
        self._closed = False

    def _send(self, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        response = _get_http_client().post(
            self._stream_url,
            headers=headers,
            json={"baton": self._baton, "requests": requests},
        )
        if response.is_error:
            raise sqlite3.OperationalError(f"Turso HTTP error {response.status_code}: {response.text[:300]}")
        payload = response.json()
        self._baton = payload.get("baton")
        base_url = payload.get("base_url")
        if base_url:
            self._stream_url = f"{str(base_url).rstrip('/')}/v2/pipeline"
        results = payload.get("results", [])
        for item in results:
            if item.get("type") == "error":
                raise _turso_error(item.get("error") or {})
        return results

    def execute(self, sql: str, params: Iterable[Any] = ()) -> TursoCursor:
        requests: list[dict[str, Any]] = []
        if not self._foreign_keys_set:
            requests.append({"type": "execute", "stmt": {"sql": "PRAGMA foreign_keys = ON"}})
            self._foreign_keys_set = True
        if self._transactional and not self._in_tx:
            requests.append({"type": "execute", "stmt": {"sql": "BEGIN"}})
            self._in_tx = True
        stmt: dict[str, Any] = {"sql": sql}
        param_list = list(params)
        if param_list:
            stmt["args"] = [_encode_arg(value) for value in param_list]
        requests.append({"type": "execute", "stmt": stmt})

        results = self._send(requests)
        exec_result = results[-1].get("response", {}).get("result", {})
        cols = tuple(str(col.get("name") or "") for col in exec_result.get("cols", []))
        rows = [
            TursoRow(cols, tuple(_decode_cell(cell) for cell in raw_row))
            for raw_row in exec_result.get("rows", [])
        ]
        affected = exec_result.get("affected_row_count")
        rowcount = int(affected) if affected is not None else -1
        return TursoCursor(rows, rowcount)

    def executescript(self, script: str) -> None:
        statements = _split_sql(script)
        if not statements:
            return
        requests: list[dict[str, Any]] = []
        if not self._foreign_keys_set:
            requests.append({"type": "execute", "stmt": {"sql": "PRAGMA foreign_keys = ON"}})
            self._foreign_keys_set = True
        for sql in statements:
            requests.append({"type": "execute", "stmt": {"sql": sql}})
        self._send(requests)

    def commit(self) -> None:
        if self._in_tx and self._baton:
            self._send([{"type": "execute", "stmt": {"sql": "COMMIT"}}, {"type": "close"}])
            self._in_tx = False
            self._baton = None
        elif self._baton:
            self._send([{"type": "close"}])
            self._baton = None

    def rollback(self) -> None:
        if self._in_tx and self._baton:
            try:
                self._send([{"type": "execute", "stmt": {"sql": "ROLLBACK"}}, {"type": "close"}])
            finally:
                self._in_tx = False
                self._baton = None
        elif self._baton:
            try:
                self._send([{"type": "close"}])
            finally:
                self._baton = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._baton:
            try:
                self._send([{"type": "close"}])
            except Exception:
                pass
            finally:
                self._baton = None
                self._in_tx = False


def connect(*, transactional: bool = False) -> sqlite3.Connection | TursoConnection:
    if settings.turso_database_url.strip():
        return TursoConnection(
            settings.turso_database_url,
            settings.turso_auth_token,
            transactional=transactional,
        )
    path = Path(settings.database_path)
    if not path.is_absolute():
        path = (Path(__file__).resolve().parent.parent / path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def initialize() -> None:
    conn = connect()
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
          id TEXT PRIMARY KEY,
          email TEXT NOT NULL UNIQUE COLLATE NOCASE,
          password_hash TEXT NOT NULL,
          memory_enabled INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS auth_rate_limits (
          client_key TEXT PRIMARY KEY,
          window_started REAL NOT NULL,
          request_count INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS provider_usage (
          owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          usage_date TEXT NOT NULL,
          request_count INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(owner_id, usage_date)
        );
        CREATE TABLE IF NOT EXISTS model_usage_events (
          id TEXT PRIMARY KEY,
          owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          usage_date TEXT NOT NULL,
          model_id TEXT NOT NULL,
          input_tokens INTEGER,
          output_tokens INTEGER,
          cached_input_tokens INTEGER,
          cache_write_input_tokens INTEGER,
          estimated_cost_usd REAL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_model_usage_owner_date ON model_usage_events(owner_id,usage_date);
        CREATE TABLE IF NOT EXISTS active_live_sessions (
          user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
          session_id TEXT NOT NULL UNIQUE,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS conversations (
          id TEXT PRIMARY KEY,
          owner_id TEXT NOT NULL DEFAULT 'legacy' REFERENCES users(id),
          title TEXT NOT NULL,
          summary TEXT NOT NULL DEFAULT '',
          summary_through INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at DESC);
        CREATE TABLE IF NOT EXISTS messages (
          id TEXT PRIMARY KEY,
          conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
          role TEXT NOT NULL CHECK(role IN ('user','assistant')),
          content TEXT NOT NULL,
          model_id TEXT,
          attachment_ids TEXT NOT NULL DEFAULT '[]',
          source_urls TEXT NOT NULL DEFAULT '[]',
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_messages_conversation_created ON messages(conversation_id, created_at);
        CREATE TABLE IF NOT EXISTS files (
          id TEXT PRIMARY KEY,
          conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
          filename TEXT NOT NULL,
          mime_type TEXT NOT NULL,
          size_bytes INTEGER NOT NULL,
          extracted_text TEXT NOT NULL DEFAULT '',
          content_b64 TEXT,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_files_conversation_created ON files(conversation_id, created_at);
        CREATE TABLE IF NOT EXISTS memories (
          id TEXT PRIMARY KEY,
          user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          content TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS activity_events (
          id TEXT PRIMARY KEY,
          owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          conversation_id TEXT,
          event_type TEXT NOT NULL,
          detail_json TEXT NOT NULL DEFAULT '{}',
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_activity_owner_created ON activity_events(owner_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS file_chunks (
          id TEXT PRIMARY KEY,
          file_id TEXT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
          chunk_index INTEGER NOT NULL,
          content TEXT NOT NULL,
          vector_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_chunks_file ON file_chunks(file_id, chunk_index);
        CREATE TABLE IF NOT EXISTS actions (
          id TEXT PRIMARY KEY,
          owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
          action_type TEXT NOT NULL,
          payload_json TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',
          result_json TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_actions_owner_status ON actions(owner_id, status);
        """)
        message_columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
        if "attachment_ids" not in message_columns:
            conn.execute("ALTER TABLE messages ADD COLUMN attachment_ids TEXT NOT NULL DEFAULT '[]'")
        if "source_urls" not in message_columns:
            conn.execute("ALTER TABLE messages ADD COLUMN source_urls TEXT NOT NULL DEFAULT '[]'")
        conversation_columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
        if "owner_id" not in conversation_columns:
            conn.execute("ALTER TABLE conversations ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'legacy'")
        if "summary" not in conversation_columns:
            conn.execute("ALTER TABLE conversations ADD COLUMN summary TEXT NOT NULL DEFAULT ''")
        if "summary_through" not in conversation_columns:
            conn.execute("ALTER TABLE conversations ADD COLUMN summary_through INTEGER NOT NULL DEFAULT 0")
        usage_columns = {row["name"] for row in conn.execute("PRAGMA table_info(model_usage_events)")}
        if "cache_write_input_tokens" not in usage_columns:
            conn.execute("ALTER TABLE model_usage_events ADD COLUMN cache_write_input_tokens INTEGER")
        file_columns = {row["name"] for row in conn.execute("PRAGMA table_info(files)")}
        if "content_b64" not in file_columns:
            conn.execute("ALTER TABLE files ADD COLUMN content_b64 TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_owner_updated ON conversations(owner_id, updated_at DESC)")
        conn.execute("INSERT OR IGNORE INTO users(id,email,password_hash,created_at) VALUES('legacy','legacy-local@omniassist.invalid','',?)", (datetime.now(timezone.utc).isoformat(),))
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction():
    conn = connect(transactional=True)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

import base64
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image as PILImage

from app.config import settings
from app.db import TursoRow, _decode_cell, _encode_arg, _turso_pipeline_url, initialize, transaction
from app.file_service import remove_file
from app.main import app


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self.is_error = status_code >= 400
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


class _FakeTursoClient:
    """In-memory SQLite server speaking Turso's Hrana v2 /v2/pipeline HTTP protocol."""

    def __init__(self):
        self.sqlite = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self.calls: list[dict] = []
        self._baton_counter = 0
        self._active_batons: set[str] = set()

    def post(self, url: str, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers or {}, "json": json or {}})
        body = json or {}
        baton = body.get("baton")
        if baton is None:
            self._baton_counter += 1
            baton = f"baton-{self._baton_counter}"
            self._active_batons.add(baton)

        results = []
        for req in body.get("requests", []):
            req_type = req.get("type")
            if req_type == "close":
                self._active_batons.discard(baton)
                baton = None
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            if req_type == "execute":
                stmt = req["stmt"]
                sql = stmt["sql"]
                args = [_decode_arg(arg) for arg in stmt.get("args", [])]
                try:
                    cursor = self.sqlite.execute(sql, args)
                    cols = [{"name": col[0], "decltype": None} for col in (cursor.description or ())]
                    raw_rows = cursor.fetchall() if cursor.description else []
                    encoded_rows = [[_encode_arg(cell) for cell in row] for row in raw_rows]
                    results.append({
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": cols,
                                "rows": encoded_rows,
                                "affected_row_count": cursor.rowcount,
                                "last_insert_rowid": cursor.lastrowid,
                            },
                        },
                    })
                except sqlite3.Error as exc:
                    results.append({"type": "error", "error": {"message": str(exc)}})

        return _FakeHttpResponse(200, {"baton": baton, "base_url": None, "results": results})

    def close(self):
        self.sqlite.close()


def _decode_arg(arg: dict):
    kind = arg.get("type")
    if kind == "null":
        return None
    if kind == "integer":
        return int(arg["value"])
    if kind == "float":
        return float(arg["value"])
    if kind == "blob":
        return base64.b64decode(arg["base64"])
    return arg.get("value")


class TursoDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.prev_turso_url = settings.turso_database_url
        self.prev_turso_token = settings.turso_auth_token
        self.prev_upload_dir = settings.upload_dir
        self.prev_openai_key = settings.openai_api_key
        settings.turso_database_url = "libsql://omniassist-test-user.turso.io"
        settings.turso_auth_token = "test-turso-token"
        settings.upload_dir = str(Path(self.temp.name) / "uploads")
        settings.openai_api_key = "test-only-key"
        self.fake_turso = _FakeTursoClient()
        self.patcher = patch("app.db._get_http_client", return_value=self.fake_turso)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.fake_turso.close()
        settings.turso_database_url = self.prev_turso_url
        settings.turso_auth_token = self.prev_turso_token
        settings.upload_dir = self.prev_upload_dir
        settings.openai_api_key = self.prev_openai_key
        self.temp.cleanup()

    def test_url_normalization_and_row_conversion(self):
        self.assertEqual(
            _turso_pipeline_url("libsql://my-db-org.turso.io/"),
            "https://my-db-org.turso.io/v2/pipeline",
        )
        self.assertEqual(
            _turso_pipeline_url("https://my-db-org.turso.io"),
            "https://my-db-org.turso.io/v2/pipeline",
        )
        row = TursoRow(("id", "email"), ("u1", "a@b.test"))
        self.assertEqual(row["id"], "u1")
        self.assertEqual(row[1], "a@b.test")
        self.assertEqual(dict(row), {"id": "u1", "email": "a@b.test"})
        self.assertIsNone(_decode_cell({"type": "null"}))
        self.assertEqual(_decode_cell({"type": "integer", "value": "42"}), 42)

    def test_register_login_and_file_persistence_via_turso(self):
        initialize()
        with TestClient(app) as client:
            reg = client.post(
                "/api/auth/register",
                json={"email": "RenderUser@Example.COM", "password": "sufficient-test-password"},
            )
            self.assertEqual(reg.status_code, 200)
            dup = client.post(
                "/api/auth/register",
                json={"email": "renderuser@example.com", "password": "sufficient-test-password"},
            )
            self.assertEqual(dup.status_code, 409)

            bad = client.post(
                "/api/auth/login",
                json={"email": "renderuser@example.com", "password": "wrong-password-123"},
            )
            self.assertEqual(bad.status_code, 401)

            good = client.post(
                "/api/auth/login",
                json={"email": "renderuser@example.com", "password": "sufficient-test-password"},
            )
            self.assertEqual(good.status_code, 200)
            token = good.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            conv = client.post("/api/conversations", json={}, headers=headers).json()
            img_buf = io.BytesIO()
            PILImage.new("RGB", (8, 8), color=(10, 20, 30)).save(img_buf, format="PNG")
            uploaded = client.post(
                "/api/files",
                data={"conversation_id": conv["id"]},
                files={"file": ("pixel.png", img_buf.getvalue(), "image/png")},
                headers=headers,
            )
            self.assertEqual(uploaded.status_code, 200)
            file_id = uploaded.json()["id"]

            # Simulate Render ephemeral disk wipe: remove local .bin file and verify DB fallback
            remove_file(file_id)
            captured_messages = []

            async def fake_stream(_model, messages, on_usage=None):
                captured_messages.extend(messages)
                if on_usage:
                    on_usage({"input_tokens": 5, "output_tokens": 3})
                yield "Image received after restart."

            with patch("app.main.stream_completion", fake_stream):
                chat = client.post(
                    "/api/chat/stream",
                    json={
                        "conversation_id": conv["id"],
                        "message": "Describe this image",
                        "model_id": "openai:gpt-4o-mini",
                        "file_ids": [file_id],
                    },
                    headers=headers,
                )
            self.assertEqual(chat.status_code, 200)
            self.assertEqual(len(captured_messages[0]["images"]), 1)

    def test_transaction_rolls_back_on_exception(self):
        initialize()
        try:
            with transaction() as conn:
                conn.execute(
                    "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                    ("u-rollback", "rollback@example.test", "hash", "2026-01-01T00:00:00Z"),
                )
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        with transaction() as conn:
            row = conn.execute("SELECT id FROM users WHERE id=?", ("u-rollback",)).fetchone()
        self.assertIsNone(row)


if __name__ == "__main__":
    unittest.main()

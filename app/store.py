import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from cryptography.fernet import Fernet


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class UserStore:
    def __init__(self, path: Path, key: str):
        self.path = path
        self.cipher = Fernet(key.encode("ascii"))
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    qq_auth BLOB,
                    linked_at TEXT
                )
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, label: str):
        user_id, token = uuid4().hex, "vss_" + secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute(
                "INSERT INTO users (id, label, token_hash, created_at) VALUES (?, ?, ?, ?)",
                (user_id, label, token_hash(token), now()),
            )
        return self.get(user_id), token

    def get(self, user_id: str):
        with self.connect() as db:
            return db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def authenticate(self, token: str):
        with self.connect() as db:
            return db.execute("SELECT * FROM users WHERE token_hash = ?", (token_hash(token),)).fetchone()

    def list(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM users ORDER BY created_at, id").fetchall()

    def rotate_token(self, user_id: str):
        token = "vss_" + secrets.token_urlsafe(32)
        with self.connect() as db:
            result = db.execute("UPDATE users SET token_hash = ? WHERE id = ?", (token_hash(token), user_id))
            return token if result.rowcount else None

    def save_auth(self, user_id: str, auth: dict):
        # Only persist the fields required by the shop endpoint, bound to this service user.
        data = {"user_id": user_id, "userId": auth["userId"], "tid": auth["tid"]}
        blob = self.cipher.encrypt(json.dumps(data).encode("utf-8"))
        with self.connect() as db:
            db.execute("UPDATE users SET qq_auth = ?, linked_at = ? WHERE id = ?", (blob, now(), user_id))

    def read_auth(self, user):
        data = json.loads(self.cipher.decrypt(user["qq_auth"]))
        if data.pop("user_id") != user["id"]:
            raise ValueError("QQ credential does not belong to this user")
        return data

    def clear_auth(self, user_id: str, expected=None):
        with self.connect() as db:
            if expected is None:
                result = db.execute("UPDATE users SET qq_auth = NULL, linked_at = NULL WHERE id = ?", (user_id,))
            else:
                result = db.execute(
                    "UPDATE users SET qq_auth = NULL, linked_at = NULL WHERE id = ? AND qq_auth = ?",
                    (user_id, expected),
                )
            return bool(result.rowcount)

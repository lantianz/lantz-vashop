import logging
import secrets
import threading
import time
from dataclasses import dataclass
from uuid import uuid4

from .qq import LoginSession
from .store import UserStore

logger = logging.getLogger(__name__)
ACTIVE = {"starting", "waiting", "scanned"}
GROUP_BIND_TTL = 300


@dataclass
class LoginAttempt:
    id: str
    session: LoginSession
    started_at: float
    ended_at: float | None = None
    cancelled: bool = False
    binding_ticket: str | None = None
    pending_auth: dict | None = None
    confirmation: str | None = None


class LoginManager:
    def __init__(self, store: UserStore, max_active: int = 32):
        self.store = store
        self.max_active = max_active
        self.attempts: dict[str, LoginAttempt] = {}
        self.group_tickets: dict[str, tuple[str, float]] = {}
        self.lock = threading.Lock()
        self.running = 0

    def _prune(self):
        now = time.monotonic()
        cutoff = now - GROUP_BIND_TTL
        expired = [uid for uid, attempt in self.attempts.items()
                   if attempt.ended_at is not None and attempt.ended_at < cutoff]
        for uid in expired:
            self.attempts.pop(uid)
        for ticket, (_, expires_at) in list(self.group_tickets.items()):
            if expires_at <= now:
                self._drop_group_ticket(ticket)

    def start(self, user_id: str, rebind: bool):
        with self.lock:
            self._prune()
            existing = self.attempts.get(user_id)
            if existing and existing.ended_at is None:
                return self._snapshot(user_id)
            if self.store.get(user_id)["qq_auth"] and not rebind:
                return self._snapshot(user_id, linked=True)
            if existing and time.monotonic() - existing.started_at < 10:
                raise RuntimeError("cooldown")
            self._start_attempt(user_id)
            return self._snapshot(user_id)

    def _start_attempt(self, key: str, binding_ticket: str | None = None):
        if self.running >= self.max_active:
            raise RuntimeError("busy")
        attempt = LoginAttempt(
            uuid4().hex, LoginSession(), time.monotonic(), binding_ticket=binding_ticket
        )
        self.attempts[key] = attempt
        self.running += 1
        try:
            threading.Thread(target=self._run, args=(key, attempt), daemon=True).start()
        except Exception:
            self.running -= 1
            self.attempts.pop(key, None)
            raise

    def _run(self, key: str, attempt: LoginAttempt):
        session = attempt.session
        try:
            session.run()
            with self.lock:
                if not attempt.cancelled and self.attempts.get(key) is attempt and session.result:
                    session.state = "success"
                    if attempt.binding_ticket is None:
                        self.store.save_auth(key, session.result)
                        session.message = "QQ 登录成功，凭证已保存"
                    else:
                        attempt.pending_auth = session.result
                        attempt.confirmation = secrets.token_hex(12)
                        session.message = "QQ 登录成功，请回到群里发送确认命令"
        except Exception as exc:
            logger.warning("Login worker failed: %s", type(exc).__name__)
            session.state = "error"
            session.message = "登录处理失败，请重新扫码"
        finally:
            with self.lock:
                self.running -= 1
                session.qr_bytes = b""
                session.result = None
                session.http.cookies.clear()
                attempt.ended_at = time.monotonic()

    def _snapshot(self, user_id: str, linked: bool = False):
        has_auth = bool(self.store.get(user_id)["qq_auth"])
        attempt = self.attempts.get(user_id)
        if linked or not attempt or (attempt.session.state == "success" and not has_auth):
            return {"login_id": None, "state": "linked" if has_auth else "idle",
                    "message": "QQ 已绑定" if has_auth else "尚未登录", "has_qr": False, "qq_linked": has_auth}
        session = attempt.session
        return {"login_id": attempt.id, "state": session.state, "message": session.message,
                "has_qr": bool(session.qr_bytes) and session.state in ACTIVE, "qq_linked": has_auth}

    def status(self, user_id: str):
        with self.lock:
            self._prune()
            return self._snapshot(user_id)

    def qr(self, user_id: str, login_id: str):
        with self.lock:
            attempt = self.attempts.get(user_id)
            if not attempt or attempt.id != login_id or attempt.session.state not in ACTIVE:
                return None
            return attempt.session.qr_bytes or None

    def _drop_group_ticket(self, ticket: str):
        self.group_tickets.pop(ticket, None)
        for key, attempt in list(self.attempts.items()):
            if attempt.binding_ticket == ticket:
                del self.attempts[key]
                attempt.cancelled = True
                attempt.session.cancel()

    def group_ticket(self, user_id: str):
        with self.lock:
            self._prune()
            for ticket, (owner, _) in self.group_tickets.items():
                if owner == user_id:
                    return ticket
            ticket = secrets.token_urlsafe(24)
            self.group_tickets[ticket] = (user_id, time.monotonic() + GROUP_BIND_TTL)
            return ticket

    def group_start(self, ticket: str):
        with self.lock:
            self._prune()
            if ticket not in self.group_tickets:
                return None
            key = "group-" + secrets.token_urlsafe(24)
            self._start_attempt(key, binding_ticket=ticket)
            return key

    def group_status(self, key: str):
        with self.lock:
            self._prune()
            attempt = self.attempts.get(key)
            if not attempt or attempt.binding_ticket is None:
                return None
            session = attempt.session
            return {
                "state": session.state,
                "message": session.message,
                "has_qr": bool(session.qr_bytes) and session.state in ACTIVE,
                "confirmation": attempt.confirmation,
            }

    def group_qr(self, key: str):
        with self.lock:
            self._prune()
            attempt = self.attempts.get(key)
            if not attempt or attempt.binding_ticket is None or attempt.session.state not in ACTIVE:
                return None
            return attempt.session.qr_bytes or None

    def group_confirm(self, user_id: str, code: str):
        with self.lock:
            self._prune()
            attempt = next(
                (item for item in self.attempts.values() if item.confirmation == code),
                None,
            )
            if not attempt or not attempt.pending_auth or not attempt.binding_ticket:
                return False
            ticket = attempt.binding_ticket
            if self.group_tickets[ticket][0] != user_id:
                return False
            self.store.save_auth(user_id, attempt.pending_auth)
            self._drop_group_ticket(ticket)
            return True

    def logout(self, user_id: str):
        with self.lock:
            attempt = self.attempts.pop(user_id, None)
            if attempt:
                attempt.cancelled = True
                attempt.session.cancel()
            for ticket, (owner, _) in list(self.group_tickets.items()):
                if owner == user_id:
                    self._drop_group_ticket(ticket)
            self.store.clear_auth(user_id)

"""Session-cookie authentication and CSRF protection for the web UI."""

from __future__ import annotations

import hmac
import secrets
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status
from itsdangerous import BadSignature, URLSafeTimedSerializer

from ..config import Settings

SESSION_COOKIE = "aimemory_session"
CSRF_COOKIE = "aimemory_csrf"
CSRF_FIELD = "csrf_token"
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_ATTEMPTS = 10


class LoginThrottle:
    """In-process sliding window; adequate for a single-user local service."""

    def __init__(self, max_attempts: int = LOGIN_MAX_ATTEMPTS, window: int = LOGIN_WINDOW_SECONDS):
        self.max_attempts = max_attempts
        self.window = window
        self._attempts: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> bool:
        now = time.monotonic()
        bucket = self._attempts[key]
        while bucket and now - bucket[0] > self.window:
            bucket.popleft()
        return len(bucket) < self.max_attempts

    def record_failure(self, key: str) -> None:
        self._attempts[key].append(time.monotonic())

    def reset(self, key: str) -> None:
        self._attempts.pop(key, None)


class SessionAuth:
    def __init__(self, settings: Settings, secret: str) -> None:
        self.settings = settings
        self.serializer = URLSafeTimedSerializer(secret, salt="aimemory-session")
        self.throttle = LoginThrottle()
        self.enabled = settings.ui_auth
        self.credential = settings.ui_credential

    def verify_credential(self, candidate: str) -> bool:
        if not self.enabled:
            return True
        supplied = candidate.strip().encode()
        accepted = [
            secret.encode() for secret in {self.settings.ui_password, self.settings.token} if secret
        ]
        # Compare against every configured secret so timing does not reveal which matched.
        results = [hmac.compare_digest(supplied, secret) for secret in accepted]
        return any(results)

    def issue(self, identity: str = "owner") -> str:
        return self.serializer.dumps({"sub": identity})

    def read(self, token: str | None) -> str | None:
        if not token:
            return None
        try:
            payload = self.serializer.loads(token, max_age=self.settings.session_max_age)
        except BadSignature:
            return None
        return payload.get("sub") if isinstance(payload, dict) else None

    def current_user(self, request: Request) -> str | None:
        if not self.enabled:
            return "local"
        return self.read(request.cookies.get(SESSION_COOKIE))

    def require_user(self, request: Request) -> str:
        user = self.current_user(request)
        if user is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="sign in required")
        return user

    @staticmethod
    def client_key(request: Request) -> str:
        return request.client.host if request.client else "unknown"


def issue_csrf() -> str:
    return secrets.token_urlsafe(24)


def verify_csrf(request_token: str | None, cookie_token: str | None) -> bool:
    if not request_token or not cookie_token:
        return False
    return hmac.compare_digest(request_token, cookie_token)

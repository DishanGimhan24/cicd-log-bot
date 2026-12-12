import os
import time
import hmac
import hashlib
import secrets
from collections import defaultdict
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from fastapi import Request, HTTPException, Depends

SESSION_COOKIE_NAME = "cicd_admin_session"
CSRF_COOKIE_NAME = "cicd_csrf_token"
SESSION_MAX_AGE_SECONDS = 3600 * 8  # පැය 8කින් Session එක කල් ඉකුත් වේ

# Login Rate Limiting (Brute-force ප්‍රහාර වැළැක්වීමට)
LOGIN_ATTEMPTS: dict[str, list[float]] = defaultdict(list)
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 300  # විනාඩි 5ක් තුළ උපරිම උත්සාහයන් 5යි


def _get_serializer() -> URLSafeTimedSerializer:
    secret = os.getenv("SESSION_SECRET_KEY", "").strip()
    if len(secret) < 32:
        raise RuntimeError("SESSION_SECRET_KEY must be set (at least 32 chars) for secure sessions.")
    return URLSafeTimedSerializer(secret_key=secret, salt="cicd-dashboard-auth-v1")


def check_login_rate_limit(client_ip: str):
    now = time.time()
    recent = [ts for ts in LOGIN_ATTEMPTS[client_ip] if now - ts < LOGIN_WINDOW_SECONDS]
    LOGIN_ATTEMPTS[client_ip] = recent
    if len(recent) >= MAX_LOGIN_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Try again in 5 minutes.",
        )


def record_failed_login(client_ip: str):
    LOGIN_ATTEMPTS[client_ip].append(time.time())


def clear_login_attempts(client_ip: str):
    LOGIN_ATTEMPTS.pop(client_ip, None)


def verify_admin_credentials(username: str, password: str) -> bool:
    expected_user = os.getenv("DASHBOARD_USERNAME", "admin").strip()
    stored_hash = os.getenv("DASHBOARD_PASSWORD_HASH", "").strip()
    if not stored_hash or ":" not in stored_hash:
        return False

    user_ok = hmac.compare_digest(username.strip(), expected_user)
    salt, expected_digest = stored_hash.split(":", 1)
    computed_digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000
    ).hex()
    pass_ok = hmac.compare_digest(computed_digest, expected_digest)
    return user_ok and pass_ok


def create_session_tokens(username: str) -> tuple[str, str]:
    """Signed session cookie අගය සහ CSRF token එක සාදයි."""
    csrf_token = secrets.token_urlsafe(32)
    serializer = _get_serializer()
    session_payload = {
        "sub": username,
        "role": "admin",
        "csrf": csrf_token,
        "iat": int(time.time()),
    }
    signed_session = serializer.dumps(session_payload)
    return signed_session, csrf_token


def require_authenticated_user(request: Request) -> dict:
    """සියලුම /api/runs read/write endpoints සඳහා valid session එකක් තහවුරු කරයි."""
    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_cookie:
        raise HTTPException(status_code=401, detail="Authentication required")

    serializer = _get_serializer()
    try:
        data = serializer.loads(raw_cookie, max_age=SESSION_MAX_AGE_SECONDS)
    except SignatureExpired:
        raise HTTPException(status_code=401, detail="Session expired. Please log in again.")
    except BadSignature:
        raise HTTPException(status_code=401, detail="Invalid session cookie")

    if data.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    return data


def require_csrf_protection(request: Request, user_session: dict = Depends(require_authenticated_user)) -> dict:
    """POST/PUT/DELETE වැනි state-changing requests සඳහා CSRF header එක පරීක්ෂා කරයි."""
    header_csrf = request.headers.get("X-CSRF-Token", "")
    session_csrf = user_session.get("csrf", "")
    if not header_csrf or not session_csrf or not hmac.compare_digest(header_csrf, session_csrf):
        raise HTTPException(status_code=403, detail="CSRF token validation failed")
    return user_session
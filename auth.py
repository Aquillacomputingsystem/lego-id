#!/usr/bin/env python3
"""
BrickID auth -- users, hashing, sessions.

Design notes:
  * Stdlib only (hashlib/hmac/secrets).  No pip dependencies, consistent with
    the rest of the app.
  * Users live in AUTH_FILE on the persistent volume (default: ./auth.json),
    mode 0600.  Passwords are PBKDF2-HMAC-SHA256, 600k iterations, per-user
    random salt.
  * Sessions are STATELESS: the cookie is "<sid>.<hmac>" where the HMAC is
    over the sid with a server secret stored beside the users.  Nothing is
    kept in memory, so a restart does not log everyone out and no session
    table can leak or grow unbounded.
  * The HMAC payload includes the username, so deleting a user invalidates
    that user's existing cookies without needing a session store.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AUTH_FILE = os.path.join(HERE, "auth.json")

PBKDF2_ITERATIONS = 600_000
SESSION_TTL = 30 * 24 * 3600          # 30 days, always; no remember-me toggle
COOKIE_NAME = "brickid_session"

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,31}$")
MIN_PASSWORD = 10

_lock = threading.Lock()


# ---------------------------------------------------------------- storage

def _default():
    return {"version": 1, "secret": secrets.token_hex(32), "users": []}


def load():
    """Read auth.json, creating it (with a secret) if absent."""
    with _lock:
        return _load_locked()


def _load_locked():
    if not os.path.exists(AUTH_FILE):
        data = _default()
        _save_locked(data)
        return data
    try:
        with open(AUTH_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = _default()
        _save_locked(data)
        return data
    if not data.get("secret"):
        data["secret"] = secrets.token_hex(32)
        _save_locked(data)
    data.setdefault("users", [])
    return data


def _save_locked(data):
    tmp = AUTH_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    finally:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, AUTH_FILE)


def save(data):
    with _lock:
        _save_locked(data)


# ---------------------------------------------------------------- passwords

def hash_password(password, salt=None, iterations=PBKDF2_ITERATIONS):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password, encoded):
    try:
        scheme, iters, salt, digest = encoded.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False


# ---------------------------------------------------------------- users

def find_user(data, username):
    for u in data["users"]:
        if u["username"].lower() == username.lower():
            return u
    return None


def has_admin(data=None):
    data = data or _load_locked()
    return any(u.get("role") == "admin" for u in data["users"])


def list_users(data):
    """Public view -- never includes hashes or salts."""
    return [{"username": u["username"], "role": u.get("role", "user"),
             "created": u.get("created")} for u in data["users"]]


def validate_new_user(username, password):
    if not USERNAME_RE.match(username or ""):
        return "Username must be 2-32 chars: letters, digits, dot, dash, underscore."
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        return f"Password must be at least {MIN_PASSWORD} characters."
    return None


def create_user(username, password, role="user", data=None):
    """Add a user.  Returns (user_public, None) or (None, error)."""
    with _lock:
        data = data or _load_locked()
        err = validate_new_user(username, password)
        if err:
            return None, err
        if find_user(data, username):
            return None, "That username is already taken."
        user = {
            "username": username,
            "role": role,
            "password": hash_password(password),
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        data["users"].append(user)
        _save_locked(data)
        return {"username": user["username"], "role": user["role"],
                "created": user["created"]}, None


def delete_user(username, actor):
    """Delete a user.  Refuses to remove the last admin or yourself."""
    with _lock:
        data = _load_locked()
        target = find_user(data, username)
        if not target:
            return "No such user."
        if actor and target["username"].lower() == actor.lower():
            return "You cannot delete your own account."
        admins = [u for u in data["users"] if u.get("role") == "admin"]
        if target.get("role") == "admin" and len(admins) <= 1:
            return "Cannot delete the last admin."
        data["users"] = [u for u in data["users"]
                         if u["username"].lower() != username.lower()]
        _save_locked(data)
        return None


def authenticate(username, password):
    """Return the public user dict on success, else None."""
    data = load()
    user = find_user(data, username or "")
    if not user:
        # Burn comparable time so a missing user is not distinguishable
        # from a wrong password by timing.
        hash_password(password or "", salt="00" * 16, iterations=PBKDF2_ITERATIONS)
        return None
    if not verify_password(password or "", user["password"]):
        return None
    return {"username": user["username"], "role": user.get("role", "user")}


# ---------------------------------------------------------------- sessions

def _sign(secret, payload):
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def make_token(username, data=None):
    """Cookie value: <payload>.<hmac> where payload = <sid>|<username>|<exp>."""
    data = data or load()
    sid = secrets.token_urlsafe(16)
    exp = int(time.time()) + SESSION_TTL
    payload = f"{sid}|{username}|{exp}"
    return f"{payload}.{_sign(data['secret'], payload)}"


def read_token(token, data=None):
    """Validate a cookie value.  Returns the user dict or None."""
    if not token or "." not in token:
        return None
    data = data or load()
    payload, _, sig = token.rpartition(".")
    expected = _sign(data["secret"], payload)
    if not hmac.compare_digest(sig, expected):
        return None
    bits = payload.split("|")
    if len(bits) != 3:
        return None
    _, username, exp = bits
    try:
        if int(exp) < int(time.time()):
            return None
    except ValueError:
        return None
    user = find_user(data, username)
    if not user:
        return None                      # deleted user -> cookie dead
    return {"username": user["username"], "role": user.get("role", "user")}


def cookie_header(token, secure=False):
    parts = [f"{COOKIE_NAME}={token}", "Path=/", "HttpOnly", "SameSite=Lax",
             f"Max-Age={SESSION_TTL}"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie_header(secure=False):
    parts = [f"{COOKIE_NAME}=", "Path=/", "HttpOnly", "SameSite=Lax", "Max-Age=0"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


# ---------------------------------------------------------------- rate limit

class RateLimiter:
    """Fixed-window attempt limiter, in memory.  10 tries / 5 minutes / IP."""

    def __init__(self, limit=10, window=300):
        self.limit = limit
        self.window = window
        self._hits = {}
        self._lock = threading.Lock()

    def blocked(self, key):
        now = time.time()
        with self._lock:
            recent = [t for t in self._hits.get(key, []) if now - t < self.window]
            self._hits[key] = recent
            return len(recent) >= self.limit

    def record(self, key):
        now = time.time()
        with self._lock:
            recent = [t for t in self._hits.get(key, []) if now - t < self.window]
            recent.append(now)
            self._hits[key] = recent

    def reset(self, key):
        with self._lock:
            self._hits.pop(key, None)


limiter = RateLimiter()

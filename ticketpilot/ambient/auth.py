"""Staff authentication and rate limits (spec-live 'Auth and limits').

One reviewer credential from the environment and a signed, expiring session cookie. No user database and no third-party library:
the token is `base64url(json) . hex(HMAC-SHA256)`, compared in constant time. The credentials and the signing secret live only in
environment variables; nothing here ever prints or logs them."""
import base64
import hashlib
import hmac
import json
import os
import time
from collections import defaultdict, deque

COOKIE = "tp_session"
SESSION_TTL_S = 8 * 3600
MIN_SECRET_CHARS = 16
ENV_USER, ENV_PASSWORD, ENV_SECRET = "TICKETPILOT_REVIEWER_USER", "TICKETPILOT_REVIEWER_PASSWORD", "TICKETPILOT_SESSION_SECRET"


class ConfigError(Exception):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Auth:
    def __init__(self, user: str, password: str, secret: str, ttl_s: float = SESSION_TTL_S, clock=time.time):
        self._user, self._password, self._secret = user, password, secret.encode()
        self.ttl_s, self.clock = ttl_s, clock

    def check(self, user: str, password: str) -> bool:
        """Both fields are always compared, so the time taken does not say which one was wrong."""
        ok_user = hmac.compare_digest(str(user).encode(), self._user.encode())
        ok_pass = hmac.compare_digest(str(password).encode(), self._password.encode())
        return ok_user and ok_pass

    def _sign(self, body: str) -> str:
        return hmac.new(self._secret, body.encode(), hashlib.sha256).hexdigest()

    def issue(self, user: str) -> str:
        body = _b64(json.dumps({"u": user, "exp": int(self.clock() + self.ttl_s)}).encode())
        return f"{body}.{self._sign(body)}"

    def verify(self, token: str) -> str | None:
        """The user a valid, unexpired token was issued to, else None. Anything malformed is simply None."""
        try:
            body, sig = token.split(".", 1)
            if not hmac.compare_digest(sig.encode(), self._sign(body).encode()):
                return None
            claims = json.loads(_unb64(body))
            return claims["u"] if claims["exp"] > self.clock() and claims["u"] == self._user else None
        except (ValueError, KeyError, TypeError, AttributeError):
            return None


def from_env(env=None) -> Auth | None:
    """None when no staff credentials are configured (open, for localhost only). A half-configured setup is an error, never open."""
    env = os.environ if env is None else env
    user, password, secret = env.get(ENV_USER, ""), env.get(ENV_PASSWORD, ""), env.get(ENV_SECRET, "")
    if not (user or password or secret):
        return None
    missing = [n for n, v in ((ENV_USER, user), (ENV_PASSWORD, password), (ENV_SECRET, secret)) if not v]
    if missing:
        raise ConfigError(f"staff auth is half configured; also set {', '.join(missing)}")
    if len(secret) < MIN_SECRET_CHARS:
        raise ConfigError(f"{ENV_SECRET} must be at least {MIN_SECRET_CHARS} characters")
    return Auth(user, password, secret)


class RateLimiter:
    """At most `limit` hits per key in a sliding `window_s`. In memory, so it resets with the process."""

    def __init__(self, limit: int, window_s: float, clock=time.time):
        self.limit, self.window_s, self.clock = limit, window_s, clock
        self._hits: dict[str, deque] = defaultdict(deque)

    def _purge(self, key: str) -> deque:
        q, cutoff = self._hits[key], self.clock() - self.window_s
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._hits.pop(key, None)
            return self._hits[key]
        return q

    def check(self, key: str) -> bool:
        """Would another hit be allowed? Records nothing."""
        return len(self._purge(key)) < self.limit

    def hit(self, key: str) -> None:
        self._purge(key).append(self.clock())

    def allow(self, key: str) -> bool:
        """Check, and record the hit if it is allowed."""
        if not self.check(key):
            return False
        self.hit(key)
        return True


def client_ip(request, trust_proxy: bool) -> str:
    """The caller's address. Behind a proxy (Render) every connection comes from the proxy, so the first X-Forwarded-For hop is used,
    but only when the operator says the proxy is trusted: otherwise anyone could pick their own address and dodge the limit."""
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded.strip():
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

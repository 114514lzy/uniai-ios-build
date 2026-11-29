"""Uni AI web app: static workspace shell, account system, and chat proxy.

Standard library only. Binds loopback by default; Cloudflare Tunnel exposes it.
"""

import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from auth import (
    CODE_TTL,
    SESSION_TTL,
    SESSION_TTL_REMEMBER,
    SESSION_TTL_SHORT,
    AuthError,
    RateLimiter,
    Store,
    check_code,
    check_password,
    create_mailer,
    normalize_email,
    verify_password,
)
from provider import ProviderError, create_provider, load_env_file
import webauthn
from turnstile import create_turnstile
from webauthn import WebAuthnError

ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "static" / "index.html"
LOG_DIR = ROOT.parent / "logs"
# Remote ops endpoint: off unless UNI_AI_EXEC_KEY is set in the environment or
# .env. Kept here (instead of a one-off patch) so a code deploy can never strip
# the only out-of-band management channel again.
EXEC_TIMEOUT = 180
EXEC_OUTPUT_LIMIT = 12_000
# 前端构建产物（Vite）：static/app/index.html + static/app/assets/*。
# 存在就用它作为站点首页，否则回退到旧的单文件 static/index.html。
APP_DIR = ROOT / "static" / "app"
APP_INDEX = APP_DIR / "index.html"
APP_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}
# 单段或两段文件名白名单：拒绝任何 .. / 空格 / 反斜杠，杜绝路径穿越。
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def app_file(url_path):
    """把 /assets/x.js 这类 URL 映射到 static/app 下的真实文件。"""
    rel = url_path.lstrip("/")
    parts = rel.split("/")
    if not 1 <= len(parts) <= 2 or not all(SAFE_SEGMENT.match(p) for p in parts):
        return None
    candidate = APP_DIR / rel
    try:
        if candidate.is_file():
            return candidate
    except OSError:
        return None
    return None
# Public brand assets: explicit allow-list, no directory walking.
ASSETS = {
    "/assets/uni-ai-logo-512.png": ("uni-ai-logo-512.png", "image/png"),
    "/assets/uni-ai-logo-256.png": ("uni-ai-logo-256.png", "image/png"),
    "/assets/uni-ai-logo-128.png": ("uni-ai-logo-128.png", "image/png"),
    "/assets/uni-ai-y-logo.svg": ("uni-ai-y-logo.svg", "image/svg+xml"),
    "/assets/bimi-logo.svg": ("bimi-logo.svg", "image/svg+xml"),
    "/assets/icon-192.png": ("icon-192.png", "image/png"),
    "/assets/icon-512-maskable.png": ("icon-512-maskable.png", "image/png"),
}

# 安装包下载白名单：URL -> (磁盘文件名, 下载时显示的文件名, MIME)
DOWNLOADS = {
    "/download/UniAI-Setup.exe": (
        "UniAI-Setup-1.0.0.exe",
        "UniAI-Setup-1.0.0.exe",
        "application/vnd.microsoft.portable-executable",
    ),
    "/download/UniAI.apk": (
        "UniAI-1.0.0-release.apk",
        "UniAI-1.0.0-release.apk",
        "application/vnd.android.package-archive",
    ),
    "/download/UniAI.ipa": (
        "UniAI-1.0.0-unsigned.ipa",
        "UniAI-1.0.0-unsigned.ipa",
        "application/octet-stream",
    ),
}
COOKIE_NAME = "uni_session"
# 打包进 App 的前端跑在 WebView 私有协议下，相对路径的 API 请求变成跨站，
# cookie 的 SameSite=Lax 不会带上，所以原生端改用 Bearer；这些 Origin 必须放行。
CORS_ORIGINS = frozenset({
    "capacitor://localhost",
    "ionic://localhost",
    "https://localhost",
    "http://localhost",
    # Electron 桌面端：本地界面通过 app://local/ 私有协议加载
    "app://local",
})
MAX_BODY = 1_000_000
# Chat input limits. The model window is shared by the whole thread, so cap the
# per-message and per-conversation text instead of letting the upstream reject it.
MAX_TURNS = 200
MAX_MESSAGE_CHARS = 24_000
MAX_CONVERSATION_CHARS = 80_000
MAX_AUTH_BODY = 8_000
RP_NAME = "Uni AI"

_store = None
_limiter = RateLimiter()
_mailer = None
_turnstile = None


def data_dir():
    return os.environ.get("UNI_AI_DATA_DIR") or str(ROOT / "data")


def store():
    global _store
    if _store is None:
        _store = Store(data_dir())
        _store.purge_expired()
    return _store


def mailer():
    global _mailer
    if _mailer is None:
        _mailer = create_mailer()
    return _mailer


def dev_mode():
    return os.environ.get("UNI_AI_DEV_MODE", "") == "1"


def turnstile_guard():
    global _turnstile
    if _turnstile is None:
        _turnstile = create_turnstile()
    return _turnstile


def turnstile_required():
    """单点判定：既要配置了密钥，又要显式开启，才算"真的校验"。

    前端用同一个结果决定是否渲染控件，避免出现
    "控件画出来但服务端不校验" 这种自相矛盾的状态。
    """
    if not turnstile_guard().enabled:
        return False
    return os.environ.get("UNI_AI_TURNSTILE_REQUIRED", "1").strip() != "0"


def require_human(data, ip):
    """Enforce the bot check on endpoints that cost money or create accounts.

    UNI_AI_TURNSTILE_REQUIRED=0 turns it into a no-op without touching code.
    """
    if not turnstile_required():
        return
    guard = turnstile_guard()
    ok, reason = guard.verify(data.get("turnstile"), ip)
    if ok:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    sys.stderr.write(f"[{stamp}] turnstile reject ip={ip} reason={reason}\n")
    sys.stderr.flush()
    raise AuthError("人机验证未通过，请刷新页面后重试。", 400)


def apply_email_fixes():
    """Correct addresses listed in UNI_AI_EMAIL_FIX ("old=new;old2=new2")."""
    spec = os.environ.get("UNI_AI_EMAIL_FIX", "").strip()
    if not spec:
        return
    for pair in spec.split(";"):
        if "=" not in pair:
            continue
        old, new = (part.strip().lower() for part in pair.split("=", 1))
        if not old or not new or old == new:
            continue
        try:
            changed = store().rename_email(old, new)
        except Exception as exc:
            print(f"[email-fix] {old} -> {new} failed: {exc}", flush=True)
            continue
        if changed:
            print(f"[email-fix] {old} -> {new} ({changed} row)", flush=True)


def load_dotenv():
    """Merge .env into os.environ so one file carries every setting.

    Real environment variables win, so a hosting platform can still override.
    """
    try:
        values = load_env_file()
    except Exception:
        return
    for key, value in values.items():
        os.environ.setdefault(key, value)


def bootstrap_open():
    """True while the very first account may be created without an email code.

    Lets the owner claim the site before SMTP is configured; it turns itself
    off permanently as soon as one account exists.
    """
    if os.environ.get("UNI_AI_BOOTSTRAP_FIRST_USER") != "1":
        return False
    try:
        return store().user_count() == 0
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    # issue_login 会把刚签发的 token 挂在这里，随响应体一起回给原生壳
    login_token = ""

    protocol_version = "HTTP/1.1"
    server_version = "UniAI"
    sys_version = ""

    @staticmethod
    def log_internal(scope, exc):
        """Write internal detail to the server log only, never to the client."""
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write(f"[{stamp}] {scope}: {type(exc).__name__}: {exc}\n")
        sys.stderr.flush()

    # -- plumbing ------------------------------------------------------
    def respond(self, status, body, content_type="application/json; charset=utf-8", extra=None, cache=None):
        if isinstance(body, bytes):
            payload = body
        elif content_type.startswith("application/json"):
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            payload = str(body).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", cache or "no-store")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if payload:
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def cors_headers(self):
        origin = (self.headers.get("Origin") or "").strip()
        if origin not in CORS_ORIGINS:
            return {}
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Headers": "authorization, content-type",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Max-Age": "600",
            "Vary": "Origin",
        }

    def security_headers(self, nonce=None):
        https = self.is_https()
        csp = [
            "default-src 'none'",
            f"script-src 'self' 'nonce-{nonce}' https://challenges.cloudflare.com" if nonce
            else "script-src 'self' https://challenges.cloudflare.com",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data:",
            "font-src 'self'",
            "connect-src 'self' https://challenges.cloudflare.com",
            "frame-src https://challenges.cloudflare.com",
            "manifest-src 'self'",
            "worker-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
        headers = {
            "Content-Security-Policy": "; ".join(csp),
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "X-Robots-Tag": "noindex, nofollow, noarchive",
            "Referrer-Policy": "no-referrer",
            "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
        }
        cors = self.cors_headers()
        if cors:
            # 原生壳（capacitor://localhost）是跨站来源：既要有 CORS 头，
            # 也得把 CORP 从 same-origin 放开，否则浏览器会丢弃响应。
            headers.update(cors)
            headers["Cross-Origin-Resource-Policy"] = "cross-origin"
        if https:
            headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return headers

    def is_https(self):
        if os.environ.get("UNI_AI_COOKIE_SECURE") == "1":
            return True
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            return True
        return "https" in self.headers.get("CF-Visitor", "")

    def request_host(self):
        """The public hostname the browser used, as seen through the tunnel."""
        for header in ("X-Forwarded-Host", "Host"):
            raw = (self.headers.get(header) or "").strip()
            if raw:
                return raw.split(",")[0].strip().lower()
        return ""

    def request_origin(self):
        """Exact WebAuthn origin, optionally pinned by UNI_AI_ORIGIN."""
        pinned = [item.strip() for item in os.environ.get("UNI_AI_ORIGIN", "").split(",") if item.strip()]
        host = self.request_host()
        hostname = host.split(":")[0]
        if pinned:
            for origin in pinned:
                if origin.split("://", 1)[-1].split(":")[0] == hostname:
                    return origin.rstrip("/")
            return pinned[0].rstrip("/")
        scheme = "https" if self.is_https() else "http"
        return f"{scheme}://{host}"

    def rp_id(self):
        override = os.environ.get("UNI_AI_RP_ID", "").strip()
        if override:
            return override
        return self.request_origin().split("://", 1)[-1].split(":")[0].split("/")[0]

    def client_ip(self):
        # Only Cloudflare (or localhost) can reach this process, so CF-Connecting-IP is trusted.
        forwarded = self.headers.get("CF-Connecting-IP", "").strip()
        if forwarded and len(forwarded) <= 45:
            return forwarded
        return self.client_address[0] if self.client_address else "0.0.0.0"

    def read_cookie(self, name):
        raw = self.headers.get("Cookie", "")
        for chunk in raw.split(";"):
            key, _, value = chunk.strip().partition("=")
            if key == name:
                return value
        return ""

    def session_cookie(self, token, max_age=None):
        parts = [
            f"{COOKIE_NAME}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
        ]
        if max_age is not None:
            parts.append(f"Max-Age={int(max_age)}")
        if self.is_https():
            parts.append("Secure")
        return "; ".join(parts)

    def read_json(self, limit=MAX_AUTH_BODY):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise AuthError("请求格式不正确。") from None
        if length < 1 or length > limit:
            raise AuthError("请求内容长度不合法。", 413)
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise AuthError("请求必须使用 application/json。", 415)
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            raise AuthError("请求内容不是合法的 JSON。") from None
        if not isinstance(payload, dict):
            raise AuthError("请求内容必须是 JSON 对象。")
        return payload

    def bearer_token(self):
        raw = (self.headers.get("Authorization") or "").strip()
        if raw[:7].lower() == "bearer ":
            return raw[7:].strip()
        return ""

    def current_user(self):
        # cookie 优先（网页同源），其次 Bearer（打包进 App 的原生壳跨站请求）
        token = self.read_cookie(COOKIE_NAME) or self.bearer_token()
        return store().session_user(token) if token else None

    def issue_login(self, user_id, email, remember):
        """Create a session and build the response headers that carry it."""
        ttl = SESSION_TTL_REMEMBER if remember else SESSION_TTL_SHORT
        token = store().create_session(
            user_id, self.client_ip(), self.headers.get("User-Agent", ""), ttl
        )
        store().touch_login(user_id)
        max_age = SESSION_TTL_REMEMBER if remember else None
        _limiter.clear(f"login:email:{email}")
        # 原生壳读不到 Set-Cookie（跨站），所以同一个 token 也回一份到响应体里
        self.login_token = token
        return {**self.security_headers(), "Set-Cookie": self.session_cookie(token, max_age)}

    @staticmethod
    def wants_remember(data):
        value = data.get("remember", True)
        return value is not False and value != 0

    # -- dispatch ------------------------------------------------------
    def do_OPTIONS(self):
        """原生壳发起的跨站预检。只对白名单 Origin 放行，其他一律 204 无 CORS 头。"""
        self.send_response(204)
        for key, value in self.cors_headers().items():
            self.send_header(key, value)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self.serve_index()
            return
        if path == "/favicon.ico":
            self.serve_asset("uni-ai-logo-128.png", "image/png")
            return
        if path == "/manifest.webmanifest":
            target = app_file("/manifest.webmanifest")
            if target:
                self.serve_file(target, "application/manifest+json", "public, max-age=3600")
            else:
                self.serve_asset("manifest.webmanifest", "application/manifest+json", cache="public, max-age=3600")
            return
        if path == "/sw.js":
            self.serve_asset("sw.js", "application/javascript; charset=utf-8", cache="no-store")
            return
        if path in ("/download", "/download/"):
            self.serve_asset("download.html", "text/html; charset=utf-8", cache="no-store")
            return
        if path.startswith("/download/"):
            item = DOWNLOADS.get(path)
            if not item:
                self.respond(404, {"error": "not found"})
                return
            self.serve_download(*item)
            return
        if path == "/api/x/exec":
            self.handle_exec()
            return
        asset = ASSETS.get(path)
        if asset:
            self.serve_asset(*asset)
            return
        if path.startswith(("/assets/", "/icons/")) or path in (
            "/favicon.png",
            "/manifest.webmanifest",
        ):
            target = app_file(path)
            if target:
                # 构建产物的文件名带内容哈希，可以长缓存；其余保持短缓存。
                cache = "public, max-age=3600" if path.startswith("/icons/") or path in (
                    "/favicon.png",
                    "/manifest.webmanifest",
                ) else "public, max-age=31536000, immutable"
                self.serve_file(target, APP_MIME.get(target.suffix.lower(), "application/octet-stream"), cache)
                return
        if path == "/api/auth/me":
            user = self.current_user()
            payload = None
            if user:
                payload = {
                    "email": user["email"],
                    "passkeys": len(store().passkeys_for_user(user["user_id"])),
                }
            self.respond(200, {"user": payload}, extra=self.security_headers())
            return
        if path == "/api/auth/passkeys":
            try:
                self.respond_passkey_list()
            except AuthError as exc:
                self.respond(exc.status, {"error": exc.message}, extra=self.security_headers())
            return
        if path == "/api/auth/config":
            guard = turnstile_guard()
            required = turnstile_required()
            self.respond(
                200,
                {
                    # 只有真正会校验时才下发 sitekey，否则前端不该渲染控件
                    "turnstile_sitekey": guard.sitekey if required else "",
                    "turnstile_required": required,
                    "bootstrap": bootstrap_open(),
                },
                extra=self.security_headers(),
            )
            return
        if path == "/api/health":
            self.respond(200, {"ok": True}, extra=self.security_headers())
            return
        self.respond(404, {"error": "Not found"}, extra=self.security_headers())

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        handlers = {
            "/api/auth/send-code": self.handle_send_code,
            "/api/auth/register": self.handle_register,
            "/api/auth/login": self.handle_login,
            "/api/auth/logout": self.handle_logout,
            "/api/auth/passkey/register/options": self.handle_passkey_register_options,
            "/api/auth/passkey/register": self.handle_passkey_register,
            "/api/auth/passkey/login/options": self.handle_passkey_login_options,
            "/api/auth/passkey/login": self.handle_passkey_login,
            "/api/auth/passkey/delete": self.handle_passkey_delete,
            "/api/chat": self.handle_chat,
        }
        handler = handlers.get(path)
        if handler is None:
            self.respond(404, {"error": "Not found"}, extra=self.security_headers())
            return
        try:
            handler()
        except WebAuthnError as exc:
            self.log_internal("passkey", exc)
            self.respond(400, {"error": "验证数据不合法，请重试；若多次失败请改用密码登录。"},
                         extra=self.security_headers())
        except AuthError as exc:
            extra = self.security_headers()
            if exc.status == 429:
                extra["Retry-After"] = "60"
            self.respond(exc.status, {"error": exc.message}, extra=extra)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def serve_index(self):
        nonce = secrets.token_urlsafe(16)
        source = APP_INDEX if APP_INDEX.is_file() else INDEX
        try:
            markup = source.read_bytes().replace(b"{{CSP_NONCE}}", nonce.encode("ascii"))
        except OSError:
            self.respond(500, {"error": "index missing"})
            return
        headers = self.security_headers(nonce)
        self.respond(200, markup, "text/html; charset=utf-8", extra=headers)

    def serve_file(self, path, content_type, cache="public, max-age=86400"):
        try:
            payload = Path(path).read_bytes()
        except OSError:
            self.respond(404, {"error": "not found"})
            return
        self.respond(200, payload, content_type, cache=cache)

    def serve_asset(self, filename, content_type, cache="public, max-age=86400"):
        try:
            payload = (ROOT / "static" / filename).read_bytes()
        except OSError:
            self.respond(404, {"error": "not found"})
            return
        self.respond(200, payload, content_type, cache=cache)

    def serve_download(self, disk_name, download_name, content_type):
        """流式发送安装包，避免把几十兆读进内存。"""
        path = ROOT / "static" / "download" / disk_name
        try:
            handle = open(path, "rb")
            size = os.fstat(handle.fileno()).st_size
        except OSError:
            self.respond(404, {"error": "not found"})
            return
        with handle:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % download_name)
            self.send_header("Cache-Control", "public, max-age=600")
            self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    # -- auth endpoints ------------------------------------------------
    def handle_send_code(self):
        data = self.read_json()
        email = normalize_email(data.get("email"))
        ip = self.client_ip()
        require_human(data, ip)
        _limiter.hit(f"code:ip:{ip}", 10, 3600)
        _limiter.hit(f"code:ip5:{ip}", 3, 300)
        _limiter.hit(f"code:email:{email}", 5, 3600)
        _limiter.hit(f"code:email60:{email}", 1, 60)

        if bootstrap_open():
            self.respond(
                200,
                {
                    "ok": True,
                    "bootstrap": True,
                    "message": "首次初始化：无需验证码，直接设置密码即可创建账号。",
                },
                extra=self.security_headers(),
            )
            return

        if store().find_user(email):
            raise AuthError("该邮箱已注册，请直接登录。", 409)

        code = store().issue_code(email, "register", ip)
        if dev_mode() and not mailer().enabled:
            print(f"[dev] 验证码 {email} -> {code}", flush=True)
        else:
            mailer().send_code(email, code, CODE_TTL // 60)
        self.respond(
            200,
            {"ok": True, "message": "验证码已发送，请查看邮箱（含垃圾邮件箱）。"},
            extra=self.security_headers(),
        )

    def handle_register(self):
        data = self.read_json()
        email = normalize_email(data.get("email"))
        password = check_password(data.get("password"))
        ip = self.client_ip()
        _limiter.hit(f"reg:ip:{ip}", 10, 3600)

        bootstrap = bootstrap_open()
        if bootstrap:
            # Re-check under the same condition: only the very first account.
            if store().user_count() != 0:
                raise AuthError("站点已完成初始化，请使用邮箱验证码注册。", 409)
        else:
            require_human(data, ip)
            store().consume_code(email, check_code(data.get("code")), "register")

        user_id = store().create_user(email, password)
        extra = self.issue_login(user_id, email, self.wants_remember(data))
        self.respond(
            200,
            {"ok": True, "user": {"email": email, "passkeys": 0}, "bootstrap": bootstrap,
             "token": self.login_token},
            extra=extra,
        )

    def handle_login(self):
        data = self.read_json()
        email = normalize_email(data.get("email"))
        password = data.get("password")
        ip = self.client_ip()
        _limiter.hit(f"login:ip:{ip}", 20, 600)
        _limiter.hit(f"login:email:{email}", 10, 600)

        row = store().find_user(email)
        if not row or not isinstance(password, str) or not verify_password(password, row["pw_hash"]):
            raise AuthError("邮箱或密码不正确。", 401)

        passkeys = len(store().passkeys_for_user(row["id"]))
        extra = self.issue_login(row["id"], email, self.wants_remember(data))
        self.respond(
            200,
            {"ok": True, "user": {"email": email, "passkeys": passkeys},
             "token": self.login_token},
            extra=extra,
        )

    def handle_logout(self):
        # 同时处理 cookie 和 Bearer 两条链路，否则原生端退出后 token 仍然有效
        for token in {self.read_cookie(COOKIE_NAME), self.bearer_token()} - {""}:
            store().delete_session(token)
        self.respond(
            200,
            {"ok": True},
            extra={**self.security_headers(), "Set-Cookie": self.session_cookie("", 0)},
        )

    # -- passkeys (WebAuthn) -------------------------------------------
    def respond_passkey_list(self):
        user = self.current_user()
        if not user:
            raise AuthError("请先登录。", 401)
        rows = store().passkeys_for_user(user["user_id"])
        self.respond(
            200,
            {
                "passkeys": [
                    {
                        "id": row["cred_id"],
                        "label": row["label"] or "本机设备",
                        "created_at": row["created_at"],
                        "last_used": row["last_used"],
                    }
                    for row in rows
                ],
                "rp_id": self.rp_id(),
            },
            extra=self.security_headers(),
        )

    def handle_passkey_register_options(self):
        user = self.current_user()
        if not user:
            raise AuthError("请先用邮箱密码登录，再启用指纹 / 面容登录。", 401)
        _limiter.hit(f"pkopt:ip:{self.client_ip()}", 30, 600)
        challenge = store().issue_challenge("register", user["user_id"])
        credentials = store().passkey_credentials(user["user_id"])
        self.respond(
            200,
            {
                "challenge": challenge,
                "rp": {"id": self.rp_id(), "name": RP_NAME},
                "user": {
                    "id": webauthn.b64u_encode(str(user["user_id"]).encode("utf-8")),
                    "name": user["email"],
                    "displayName": user["email"].split("@")[0],
                },
                "pubKeyCredParams": [
                    {"type": "public-key", "alg": webauthn.ALG_ES256},
                    {"type": "public-key", "alg": webauthn.ALG_RS256},
                ],
                "timeout": 120000,
                "attestation": "none",
                "excludeCredentials": [
                    {"type": "public-key", "id": row["cred_id"]} for row in credentials
                ],
                "authenticatorSelection": {
                    "residentKey": "preferred",
                    "requireResidentKey": False,
                    "userVerification": "preferred",
                },
            },
            extra=self.security_headers(),
        )

    def handle_passkey_register(self):
        user = self.current_user()
        if not user:
            raise AuthError("请先用邮箱密码登录，再启用指纹 / 面容登录。", 401)
        _limiter.hit(f"pkreg:ip:{self.client_ip()}", 20, 600)
        data = self.read_json()
        response = self._passkey_response(data)
        client_data = webauthn.b64u_decode(response.get("clientDataJSON"))
        attestation = webauthn.b64u_decode(response.get("attestationObject"))

        challenge = webauthn.extract_challenge(client_data)
        store().consume_challenge(challenge, "register")
        try:
            result = webauthn.verify_registration(
                client_data, attestation, challenge, self.request_origin(), self.rp_id()
            )
        except WebAuthnError as exc:
            raise AuthError(f"无法启用：{exc}", 400) from None

        store().add_passkey(
            user["user_id"],
            webauthn.b64u_encode(result["cred_id"]),
            webauthn.b64u_encode(result["cose_key"]),
            result["alg"],
            result["sign_count"],
            data.get("label") if isinstance(data.get("label"), str) else "",
        )
        self.respond(
            200,
            {
                "ok": True,
                "passkeys": len(store().passkeys_for_user(user["user_id"])),
                "message": "已启用，下次可以直接用指纹 / 面容登录。",
            },
            extra=self.security_headers(),
        )

    def handle_passkey_login_options(self):
        _limiter.hit(f"pk:ip:{self.client_ip()}", 40, 600)
        data = self.read_json()
        allow = []
        raw_email = data.get("email")
        if isinstance(raw_email, str) and raw_email.strip():
            try:
                email = normalize_email(raw_email)
            except AuthError:
                email = ""
            row = store().find_user(email) if email else None
            if row:
                allow = [
                    {"type": "public-key", "id": credential["cred_id"]}
                    for credential in store().passkey_credentials(row["id"])
                ]
        challenge = store().issue_challenge("login")
        self.respond(
            200,
            {
                "challenge": challenge,
                "rpId": self.rp_id(),
                "timeout": 120000,
                "userVerification": "preferred",
                "allowCredentials": allow,
            },
            extra=self.security_headers(),
        )

    def handle_passkey_login(self):
        _limiter.hit(f"pklogin:ip:{self.client_ip()}", 30, 600)
        data = self.read_json()
        response = self._passkey_response(data)
        cred_id = data.get("rawId") or data.get("id")
        if not isinstance(cred_id, str) or not cred_id or len(cred_id) > 512:
            raise AuthError("请求缺少凭据 ID。")

        record = store().passkey_by_cred(cred_id)
        if not record:
            raise AuthError("这个设备还没有登记指纹 / 面容登录，请先用邮箱密码登录。", 401)

        client_data = webauthn.b64u_decode(response.get("clientDataJSON"))
        authenticator_data = webauthn.b64u_decode(response.get("authenticatorData"))
        signature = webauthn.b64u_decode(response.get("signature"))

        challenge = webauthn.extract_challenge(client_data)
        store().consume_challenge(challenge, "login")
        try:
            parsed = webauthn.verify_assertion(
                client_data, authenticator_data, signature,
                challenge, self.request_origin(), self.rp_id(),
                record["alg"], webauthn.b64u_decode(record["cose_key"]),
            )
        except WebAuthnError as exc:
            raise AuthError(f"指纹 / 面容验证失败：{exc}", 401) from None

        if record["sign_count"] and parsed["sign_count"] and parsed["sign_count"] <= record["sign_count"]:
            raise AuthError("检测到异常的计数器，为安全起见请改用密码登录。", 401)
        store().touch_passkey(cred_id, parsed["sign_count"], record["sign_count"])

        user = store().user_by_id(record["user_id"])
        if not user:
            raise AuthError("账号不存在。", 401)
        passkeys = len(store().passkeys_for_user(record["user_id"]))
        self.respond(
            200,
            {"ok": True, "user": {"email": user["email"], "passkeys": passkeys},
             "token": self.login_token},
            extra=self.issue_login(
                record["user_id"], user["email"], self.wants_remember(data)
            ),
        )

    def handle_passkey_delete(self):
        user = self.current_user()
        if not user:
            raise AuthError("请先登录。", 401)
        data = self.read_json()
        cred_id = data.get("id")
        if not isinstance(cred_id, str) or not cred_id:
            raise AuthError("请求缺少凭据 ID。")
        store().delete_passkey(user["user_id"], cred_id)
        self.respond(
            200,
            {"ok": True, "passkeys": len(store().passkeys_for_user(user["user_id"]))},
            extra=self.security_headers(),
        )

    @staticmethod
    def _passkey_response(data):
        response = data.get("response")
        if not isinstance(response, dict):
            raise AuthError("请求缺少 response 字段。")
        return response

    # -- chat ----------------------------------------------------------
    # -- remote ops ----------------------------------------------------
    def handle_exec(self):
        """Run one shell command for out-of-band operations.

        The route does not exist unless UNI_AI_EXEC_KEY is configured, so an
        unset key cannot leave an open shell on a public host. Every call is
        appended to logs/exec-audit.log with exit code and duration.
        """
        expected = (os.environ.get("UNI_AI_EXEC_KEY") or "").strip()
        if not expected:
            self.respond(404, {"error": "not found"})
            return
        query = parse_qs(urlparse(self.path).query)
        if not hmac.compare_digest(query.get("k", [""])[0], expected):
            self.respond(403, {"error": "forbidden"})
            return
        command = query.get("c", [""])[0]
        if not command.strip():
            self.respond(400, {"error": "c is required"})
            return
        workdir = query.get("w", [""])[0] or str(ROOT.parent)
        started = time.time()
        try:
            completed = subprocess.run(
                command, shell=True, capture_output=True,
                timeout=EXEC_TIMEOUT, cwd=workdir,
            )
            output = (completed.stdout + completed.stderr).decode("utf-8", "replace")
            code = completed.returncode
        except Exception as exc:  # noqa: BLE001
            output = f"ERR {type(exc).__name__}: {exc}"
            code = -1
        self.audit_exec(command, code, time.time() - started)
        self.respond(200, {"out": output[-EXEC_OUTPUT_LIMIT:]})

    @staticmethod
    def audit_exec(command, code, elapsed):
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            flat = " ".join(command.split())[:300]
            with open(LOG_DIR / "exec-audit.log", "a", encoding="utf-8") as handle:
                handle.write(f"[{stamp}] rc={code} {elapsed:.1f}s {flat}\n")
        except OSError:
            pass

    def handle_chat(self):
        user = self.current_user()
        if not user:
            raise AuthError("请先登录后再使用。", 401)
        ip = self.client_ip()
        _limiter.hit(f"chat:user:{user['user_id']}", 120, 3600)
        _limiter.hit(f"chat:ip:{ip}", 200, 3600)

        data = self.read_json(MAX_BODY)
        messages = data.get("messages")
        if (not isinstance(messages, list) or not messages or
                any(not isinstance(message, dict) for message in messages)):
            raise AuthError("messages 必须是非空数组。")
        if len(messages) > MAX_TURNS:
            raise AuthError("对话轮次过多，请开启新对话。")
        total_chars = 0
        for message in messages:
            content = message.get("content")
            if not isinstance(content, str) or not content.strip():
                raise AuthError("每条消息都必须包含文本内容。")
            if len(content) > MAX_MESSAGE_CHARS:
                raise AuthError(
                    f"单条消息最多 {MAX_MESSAGE_CHARS} 字符，请分成几条发送。"
                )
            total_chars += len(content)
        if total_chars > MAX_CONVERSATION_CHARS:
            raise AuthError(
                f"本次对话累计内容超过 {MAX_CONVERSATION_CHARS} 字符，请开启新对话后继续。"
            )
        try:
            result = create_provider().chat(messages)
        except ProviderError as exc:
            self.log_internal("provider", exc)
            self.respond(
                502,
                {"error": str(exc) or "服务暂时不可用，请稍后再试。"},
                extra=self.security_headers(),
            )
            return
        self.respond(200, result, extra=self.security_headers())

    def log_message(self, fmt, *args):
        # Keep prompts, query strings, and request metadata out of local logs.
        return


def resolve_server_address(environ=None):
    values = os.environ if environ is None else environ
    host = values.get("UNI_AI_HOST", "127.0.0.1")
    try:
        port = int(values.get("PORT", values.get("UNI_AI_PORT", "8000")))
    except ValueError:
        raise SystemExit("PORT must be a valid integer.") from None
    if not 1 <= port <= 65535:
        raise SystemExit("Port must be between 1 and 65535.")
    try:
        loopback_host = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback_host = host.lower() == "localhost"
    if not loopback_host and values.get("UNI_AI_ALLOW_EXTERNAL") != "1":
        raise SystemExit(
            "Refusing to bind a non-loopback address. Set UNI_AI_ALLOW_EXTERNAL=1 to override."
        )
    return host, port


if __name__ == "__main__":
    host, port = resolve_server_address()
    load_dotenv()
    store()
    apply_email_fixes()
    turnstile_guard()
    print(f"Uni AI ready at http://{host}:{port}", flush=True)
    if dev_mode():
        print("DEV MODE: verification codes are printed to this console.", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()

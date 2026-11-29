"""OpenAI-compatible model providers and private .env configuration loading."""

from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
MAX_RESPONSE_BYTES = 2_000_000


class ProviderError(Exception):
    """Safe, user-facing provider error. Never includes request headers or secrets."""


@dataclass(frozen=True)
class ProviderSettings:
    provider: str
    base_url: str
    model: str
    api_key: str = field(repr=False)
    max_tokens: int = 4096


# Reasoning models spend output budget on hidden thinking before writing the
# visible answer. A small cap (the old 512) let the thinking consume everything
# and return an empty message, which reached users as "模型没有返回内容".
DEFAULT_MAX_TOKENS = 4096
MIN_MAX_TOKENS = 256
MAX_MAX_TOKENS = 8192


def resolve_max_tokens(values):
    raw = (values.get("UNI_AI_MAX_TOKENS") or "").strip()
    if not raw:
        return DEFAULT_MAX_TOKENS
    try:
        value = int(raw)
    except ValueError:
        raise ProviderError("UNI_AI_MAX_TOKENS 必须是整数。") from None
    if not MIN_MAX_TOKENS <= value <= MAX_MAX_TOKENS:
        raise ProviderError(
            f"UNI_AI_MAX_TOKENS 必须在 {MIN_MAX_TOKENS} 到 {MAX_MAX_TOKENS} 之间。"
        )
    return value


def load_env_file(path=ENV_FILE):
    """Load simple KEY=VALUE settings only from a private, current-user file."""
    path = Path(path)
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {}
    except OSError:
        raise ProviderError("无法安全打开 .env；请在本机检查文件类型和权限。") from None

    values = {}
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProviderError(".env 必须是普通文件，不能是链接或设备。")
        if hasattr(os, "getuid"):
            # POSIX: the file must belong to the current user and be mode 600.
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ProviderError(".env 必须是当前用户所有的普通文件，且权限必须为 600。")
        # Windows has no st_uid/os.getuid; NTFS ACLs already limit .env to the
        # service account and Administrators, so no extra mode check applies.
        with os.fdopen(fd, "r", encoding="utf-8") as env_file:
            fd = -1
            lines = env_file.read().splitlines()
        for line_number, line in enumerate(lines, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise ProviderError(f".env 第 {line_number} 行格式无效。")
            name, value = line.split("=", 1)
            name, value = name.strip(), value.strip()
            if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
                raise ProviderError(f".env 第 {line_number} 行变量名无效。")
            if value.startswith('"'):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    raise ProviderError(f".env 第 {line_number} 行引号格式无效。") from None
                if not isinstance(value, str):
                    raise ProviderError(f".env 第 {line_number} 行值格式无效。")
            elif value.startswith("'"):
                if len(value) < 2 or not value.endswith("'"):
                    raise ProviderError(f".env 第 {line_number} 行引号格式无效。")
                value = value[1:-1]
            values[name] = value
    except UnicodeDecodeError:
        raise ProviderError(".env 文件必须使用 UTF-8 编码。") from None
    finally:
        if fd >= 0:
            os.close(fd)
    return values


def load_settings(environ=None, env_path=ENV_FILE):
    process_values = os.environ if environ is None else environ
    # Hosted deployments must receive secrets only from the platform environment.
    file_values = {} if process_values.get("UNI_AI_DEPLOYMENT", "").lower() == "render" else load_env_file(env_path)
    values = {**file_values, **process_values}

    provider = values.get("UNI_AI_PROVIDER", "deepseek").strip().lower()
    max_tokens = resolve_max_tokens(values)
    if provider == "deepseek":
        return ProviderSettings(
            provider="deepseek",
            base_url=values.get("DEEPSEEK_API_BASE", "https://api.deepseek.com").strip(),
            model=values.get("DEEPSEEK_MODEL", "deepseek-flash").strip(),
            api_key=values.get("DEEPSEEK_API_KEY", "").strip(),
            max_tokens=max_tokens,
        )
    if provider == "litellm":
        return ProviderSettings(
            provider="litellm",
            base_url=values.get("LITELLM_API_BASE", values.get("UNI_AI_API_BASE", "http://127.0.0.1:4000/v1")).strip(),
            model=values.get("LITELLM_MODEL", values.get("UNI_AI_MODEL", "")).strip(),
            api_key=values.get("LITELLM_API_KEY", values.get("UNI_AI_API_KEY", "")).strip(),
            max_tokens=max_tokens,
        )
    raise ProviderError("UNI_AI_PROVIDER 仅支持 deepseek 或 litellm。")


def validate_base_url(base_url):
    message = "模型 API 地址必须是有效的 HTTP(S) URL，且不能包含凭据、查询参数或片段。"
    if not isinstance(base_url, str) or not base_url or base_url != base_url.strip():
        raise ProviderError(message)
    if any(ord(char) <= 0x20 or ord(char) == 0x7F for char in base_url):
        raise ProviderError(message)
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
        hostname = parsed.hostname
    except (ValueError, UnicodeError):
        raise ProviderError(message) from None
    if (parsed.scheme not in ("http", "https") or not parsed.netloc or not hostname or
            parsed.username or parsed.password or parsed.query or parsed.fragment or
            "?" in base_url or "#" in base_url or parsed.netloc.endswith(":") or
            "\\" in parsed.path):
        raise ProviderError(message)
    if port is not None and not 1 <= port <= 65535:
        raise ProviderError("模型 API 地址中的端口必须在 1 到 65535 之间。")
    if "%" in hostname:
        raise ProviderError(message)
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        try:
            ascii_hostname = hostname.encode("idna").decode("ascii")
        except UnicodeError:
            raise ProviderError(message) from None
        labels = ascii_hostname.rstrip(".").split(".")
        if (len(ascii_hostname) > 253 or not labels or any(
                not label or len(label) > 63 or label.startswith("-") or label.endswith("-") or
                not all(char.isalnum() or char == "-" for char in label)
                for label in labels)):
            raise ProviderError(message)
    if parsed.scheme == "http":
        hostname = hostname.lower()
        try:
            local = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            local = hostname == "localhost"
        if not local:
            raise ProviderError("远程模型 API 必须使用 HTTPS。")
    return base_url.rstrip("/")


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Do not forward Authorization credentials to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class OpenAICompatibleProvider:
    def __init__(self, settings):
        self.settings = settings
        self.base_url = validate_base_url(settings.base_url)

    def chat(self, messages, max_tokens=None):
        if not self.settings.api_key:
            raise ProviderError("未配置模型 API Key。请按 README 指引在本机配置。")
        if not self.settings.model:
            raise ProviderError("未配置模型 ID。")
        limit = max_tokens or getattr(self.settings, "max_tokens", DEFAULT_MAX_TOKENS)
        body = json.dumps({
            "model": self.settings.model,
            "messages": messages,
            "max_tokens": limit,
            "stream": False,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.settings.api_key}",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(NoRedirectHandler())
        try:
            with opener.open(request, timeout=180) as response:
                http_status = response.status
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise ProviderError("模型 API 返回重定向；出于密钥安全考虑已拒绝跟随。") from None
            raise ProviderError(f"模型 API 返回 HTTP {exc.code}。未重试请求。") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ProviderError("无法连接模型 API；请求未重试。请检查网络和 API 地址。") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ProviderError("模型 API 响应超过 2 MB 限制。")
        try:
            result = json.loads(raw)
            choice = result["choices"][0]
            answer = choice["message"]["content"]
            returned_model = result.get("model", self.settings.model)
            response_id = result.get("id", "")
            finish_reason = choice.get("finish_reason") or ""
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            raise ProviderError("模型 API 响应格式无效。") from None
        if not isinstance(answer, str) or not isinstance(returned_model, str):
            raise ProviderError("模型 API 响应字段类型无效。")
        if not answer.strip():
            # Never hand back a silent empty answer: say why, so the UI can tell
            # the user to retry or shorten the question.
            raise ProviderError(
                "模型把输出额度都用在了思考过程上，这次没有生成正式回答。请重试，或把问题拆短一点。"
                if finish_reason == "length"
                else "模型这次没有返回内容，请重试。"
            )
        return {
            "answer": answer,
            "model": returned_model,
            "http_status": http_status,
            "response_id": response_id if isinstance(response_id, str) else "",
            "provider": self.settings.provider,
            "finish_reason": finish_reason if isinstance(finish_reason, str) else "",
        }


def create_provider(settings=None, env_path=ENV_FILE):
    return OpenAICompatibleProvider(settings or load_settings(env_path=env_path))

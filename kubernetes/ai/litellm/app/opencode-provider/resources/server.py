"""Serves OpenCode's /.well-known/opencode manifest, Authentik login, and a live model catalog.

When a user runs `opencode auth login https://llm.<domain>`, OpenCode runs
`curl -fsSNv https://llm.<domain>/auth/start`. That endpoint prints a one-time
sign-in URL in the response headers and holds the connection open until the
user signs in with Authentik in their browser. Once authenticated, we match the
Authentik user to their LiteLLM account, mint a virtual key under that user,
and send it back to OpenCode's credential store.

On every OpenCode launch after that, OpenCode sends its stored key to
/config.json, which queries LiteLLM /model/info and the DGX Sparks' /v1/models
to build an up-to-date provider block with only the user's allowed models and
whichever local model is currently loaded on the Sparks.
"""

from dataclasses import dataclass, field
import html
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PORT = int(os.environ.get("PORT", "8080"))
LITELLM_URL = os.environ.get("LITELLM_URL", "http://litellm.ai.svc.cluster.local:4000").rstrip("/")
LITELLM_PUBLIC_BASE_URL = os.environ.get("LITELLM_PUBLIC_BASE_URL", "https://llm.solonsstuff.com/v1").rstrip("/")
LITELLM_MASTER_KEY = os.environ.get("LITELLM_MASTER_KEY", "").strip()
SPARK_URL = os.environ.get("SPARK_URL", "http://dgx-spark.ai.svc.cluster.local:8888").rstrip("/")
SPARK_API_BASE_MATCH = os.environ.get("SPARK_API_BASE_MATCH", "dgx-spark")
PROVIDER_ID = os.environ.get("PROVIDER_ID", "solon")
PROVIDER_NAME = os.environ.get("PROVIDER_NAME", "Solon's Homelab")
KEY_ENV_VAR = os.environ.get("KEY_ENV_VAR", "SOLON_LITELLM_KEY")

OIDC_AUTHORIZE_URL = os.environ.get("OIDC_AUTHORIZE_URL", "").strip()
OIDC_TOKEN_URL = os.environ.get("OIDC_TOKEN_URL", "").strip()
OIDC_USERINFO_URL = os.environ.get("OIDC_USERINFO_URL", "").strip()
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "").strip()
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "").strip()

INSECURE_TLS = os.environ.get("INSECURE_TLS", "false").lower() == "true"

DEFAULT_SPARK_OUTPUT_LIMIT = 32768
DEFAULT_CLOUD_OUTPUT_LIMIT = 16384
LOGIN_TTL_SECONDS = 300
MAX_PENDING_LOGINS = 50
REASONING_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

# Leading/trailing rule prevents OpenCode's .trim() from stripping the leading
# spaces on the first line of the ASCII art.
LOGIN_BANNER_LINES = [
    r"------------------------------------",
    r"  ____        _             _",
    r" / ___|  ___ | | ___  _ __ ( )___",
    r" \___ \ / _ \| |/ _ \| '_ \|// __|",
    r"  ___) | (_) | | (_) | | | | \__ \ ",
    r" |____/ \___/|_|\___/|_| |_| |___/",
    r"         H O M E L A B",
    r"------------------------------------",
    r"",
    r"Welcome to Solon's Homelab!",
    r"Open this link to sign in with Authentik:",
    r"-> %{redirect_url}",
]
LOGIN_WRITE_OUT = "%{stderr}" + r"\n".join(LOGIN_BANNER_LINES) + r"\n"


@dataclass
class PendingLogin:
    login_id: str
    state: str
    origin: str
    expires_at: float
    event: threading.Event = field(default_factory=threading.Event)
    api_key: str | None = None
    error: str | None = None


_login_lock = threading.Lock()
_logins_by_id: dict[str, PendingLogin] = {}
_logins_by_state: dict[str, PendingLogin] = {}


def _prune_expired_logins_locked(now: float):
    expired_ids = [lid for lid, s in _logins_by_id.items() if s.expires_at <= now]
    for lid in expired_ids:
        sess = _logins_by_id.pop(lid, None)
        if sess:
            _logins_by_state.pop(sess.state, None)
            sess.event.set()


def create_pending_login(origin: str) -> PendingLogin | None:
    now = time.monotonic()
    with _login_lock:
        _prune_expired_logins_locked(now)
        if len(_logins_by_id) >= MAX_PENDING_LOGINS:
            return None
        sess = PendingLogin(
            login_id=secrets.token_urlsafe(12),
            state=secrets.token_urlsafe(24),
            origin=origin,
            expires_at=now + LOGIN_TTL_SECONDS,
        )
        _logins_by_id[sess.login_id] = sess
        _logins_by_state[sess.state] = sess
        return sess


def get_pending_login(login_id: str) -> PendingLogin | None:
    now = time.monotonic()
    with _login_lock:
        _prune_expired_logins_locked(now)
        return _logins_by_id.get(login_id)


def pop_login_by_state(state: str) -> PendingLogin | None:
    now = time.monotonic()
    with _login_lock:
        _prune_expired_logins_locked(now)
        for stored_state, sess in list(_logins_by_state.items()):
            if hmac.compare_digest(stored_state, state):
                _logins_by_state.pop(stored_state, None)
                return sess
        return None


def remove_pending_login(sess: PendingLogin):
    with _login_lock:
        _logins_by_id.pop(sess.login_id, None)
        _logins_by_state.pop(sess.state, None)


def _ssl_context():
    if INSECURE_TLS:
        return ssl._create_unverified_context()
    return None


def fetch_json(
    url: str,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 5.0,
):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_loaded_spark_models() -> dict[str, dict]:
    """Return models currently loaded on the Sparks, keyed by lowercase ID."""
    if not SPARK_URL:
        return {}
    try:
        payload = fetch_json(f"{SPARK_URL}/v1/models", timeout=2.0)
    except Exception:
        return {}
    loaded = {}
    for item in payload.get("data") or []:
        model_id = str(item.get("id") or "").strip()
        if model_id:
            loaded[model_id.lower()] = item
    return loaded


def find_litellm_user(authentik_username: str) -> dict | None:
    """Match an Authentik username to an existing LiteLLM user."""
    resp = fetch_json(
        f"{LITELLM_URL}/user/list?page_size=100",
        headers={"Authorization": f"Bearer {LITELLM_MASTER_KEY}"},
        timeout=5.0,
    )
    target = authentik_username.strip().lower()
    for user in resp.get("users") or []:
        sso_id = str(user.get("sso_user_id") or "").strip().lower()
        user_id = str(user.get("user_id") or "").strip().lower()
        if sso_id and sso_id == target:
            return user
        if user_id and user_id == target:
            return user
    return None


def mint_litellm_key(user: dict, authentik_username: str) -> str:
    """Create a per-login LiteLLM virtual key tied to the user's account."""
    user_id = user["user_id"]
    payload: dict = {
        "user_id": user_id,
        "key_alias": f"opencode-{user_id}-{secrets.token_hex(3)}",
        "metadata": {
            "created_by": "litellm-opencode-provider",
            "authentik_user": authentik_username,
        },
    }
    allowed_models = user.get("models") or []
    if allowed_models:
        payload["models"] = allowed_models

    resp = fetch_json(
        f"{LITELLM_URL}/key/generate",
        headers={
            "Authorization": f"Bearer {LITELLM_MASTER_KEY}",
            "Content-Type": "application/json",
        },
        data=json.dumps(payload).encode("utf-8"),
        timeout=5.0,
    )
    key = str(resp.get("key") or "").strip()
    if not key.startswith("sk-"):
        raise RuntimeError("LiteLLM did not return a virtual key")
    return key


def format_display_name(model_name: str, is_spark: bool) -> str:
    parts = re.split(r"[-_]+", model_name)
    formatted = []
    for part in parts:
        if part.lower() in {"glm", "ai", "llm"}:
            formatted.append(part.upper())
        elif re.match(r"^\d+(\.\d+)*$", part):
            formatted.append(part)
        else:
            formatted.append(part.capitalize())
    label = " ".join(formatted)
    # Collapse version numbers split across dashes (e.g. "5 5" -> "5.5").
    label = re.sub(r"\b(\d+) (\d+)\b", r"\1.\2", label)
    return f"{label} (Sparks)" if is_spark else label


def get_reasoning_efforts(info: dict, spark_entry: dict | None, reasoning: bool) -> list[str]:
    """Return supported reasoning effort levels ordered from lowest to highest."""
    if not reasoning:
        return []

    raw_efforts: list[str] = []
    if spark_entry:
        spark_reasoning = spark_entry.get("reasoning")
        if isinstance(spark_reasoning, dict):
            supported = spark_reasoning.get("supported_efforts")
            if isinstance(supported, list):
                raw_efforts = [str(e).strip().lower() for e in supported if str(e).strip()]

    if not raw_efforts:
        levels = info.get("reasoning_effort_levels")
        if isinstance(levels, list):
            raw_efforts = [str(e).strip().lower() for e in levels if str(e).strip()]
        elif isinstance(levels, dict):
            raw_efforts = [str(k).strip().lower() for k in levels.keys() if str(k).strip()]

    if not raw_efforts:
        # OpenCode already adds low/medium/high by default for openai-compatible
        # providers, so only emit an explicit list when extra tiers are supported.
        extra_flags = (
            info.get("supports_none_reasoning_effort"),
            info.get("supports_minimal_reasoning_effort"),
            info.get("supports_xhigh_reasoning_effort"),
            info.get("supports_max_reasoning_effort"),
        )
        if any(extra_flags):
            if info.get("supports_none_reasoning_effort"):
                raw_efforts.append("none")
            if info.get("supports_minimal_reasoning_effort"):
                raw_efforts.append("minimal")
            if info.get("supports_low_reasoning_effort") is not False:
                raw_efforts.append("low")
            raw_efforts.extend(["medium", "high"])
            if info.get("supports_xhigh_reasoning_effort"):
                raw_efforts.append("xhigh")
            if info.get("supports_max_reasoning_effort"):
                raw_efforts.append("max")

    if not raw_efforts:
        return []

    seen: list[str] = []
    for effort in raw_efforts:
        if effort not in seen:
            seen.append(effort)

    rank = {name: idx for idx, name in enumerate(REASONING_EFFORT_ORDER)}
    return sorted(seen, key=lambda e: (rank.get(e, len(REASONING_EFFORT_ORDER)), seen.index(e)))


def build_models(litellm_items: list[dict], spark_models: dict[str, dict]) -> dict[str, dict]:
    models: dict[str, dict] = {}

    for item in litellm_items:
        model_name = str(item.get("model_name") or "").strip()
        if not model_name:
            continue

        info = item.get("model_info") or {}
        params = item.get("litellm_params") or {}

        mode = info.get("mode")
        if mode and mode != "chat":
            continue

        api_base = str(params.get("api_base") or "")
        is_spark = bool(SPARK_API_BASE_MATCH and SPARK_API_BASE_MATCH in api_base)

        upstream_model = str(params.get("model") or "")
        upstream_id = upstream_model.split("/", 1)[-1].strip().lower()

        spark_entry = None
        if is_spark and spark_models:
            spark_entry = spark_models.get(upstream_id) or spark_models.get(model_name.lower())
            if spark_entry is None:
                # Only one model fits on the Sparks at a time, so hide the unloaded ones.
                continue

        context_limit = None
        if spark_entry:
            context_limit = spark_entry.get("context_length") or spark_entry.get("max_model_len")
        if not context_limit:
            context_limit = info.get("max_input_tokens") or 128000

        raw_output = info.get("max_output_tokens")
        if is_spark:
            # LiteLLM sometimes reports max_output_tokens equal to the full context window,
            # which leaves OpenCode with no room for the prompt if passed through verbatim.
            if not raw_output or raw_output >= context_limit:
                output_limit = DEFAULT_SPARK_OUTPUT_LIMIT
            else:
                output_limit = min(int(raw_output), DEFAULT_SPARK_OUTPUT_LIMIT)
        else:
            output_limit = int(raw_output) if raw_output else DEFAULT_CLOUD_OUTPUT_LIMIT

        spark_caps = (spark_entry or {}).get("capabilities") or {}
        spark_reasoning = (spark_entry or {}).get("reasoning")
        tool_call = bool(info.get("supports_function_calling", True))
        vision = bool(
            spark_caps.get("vision")
            if spark_entry and "vision" in spark_caps
            else info.get("supports_vision", False)
        )
        spark_has_reasoning = "reasoning" in spark_caps or (
            isinstance(spark_reasoning, dict) and bool(spark_reasoning.get("supported_efforts"))
        )
        reasoning = bool(
            (spark_caps.get("reasoning") or (isinstance(spark_reasoning, dict) and spark_reasoning.get("supported_efforts")))
            if spark_entry and spark_has_reasoning
            else info.get("supports_reasoning", False)
        )

        model_entry: dict = {
            "name": format_display_name(model_name, is_spark),
            "tool_call": tool_call,
            "reasoning": reasoning,
            "attachment": vision,
            "modalities": {
                "input": ["text", "image"] if vision else ["text"],
                "output": ["text"],
            },
            "limit": {
                "context": int(context_limit),
                "output": int(output_limit),
            },
        }
        efforts = get_reasoning_efforts(info, spark_entry, reasoning)
        if efforts:
            model_entry["variants"] = {effort: {"reasoningEffort": effort} for effort in efforts}

        models[model_name] = model_entry

    return models


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if self.path == "/healthz":
            return
        super().log_message(fmt, *args)

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, title: str, message: str):
        body = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>{html.escape(title)}</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;padding:0 1rem;line-height:1.5}</style>"
            f"</head><body><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p></body></html>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _request_origin(self) -> str:
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or f"127.0.0.1:{PORT}"
        return f"{proto}://{host}"

    def _write_chunk(self, data: bytes):
        if data:
            self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
            self.wfile.flush()

    def _handle_auth_init(self):
        if not (OIDC_AUTHORIZE_URL and OIDC_TOKEN_URL and OIDC_USERINFO_URL and OIDC_CLIENT_ID and OIDC_CLIENT_SECRET and LITELLM_MASTER_KEY):
            self._send_json(503, {"error": "Browser login is not configured"})
            return

        origin = self._request_origin()
        sess = create_pending_login(origin)
        if sess is None:
            self._send_json(429, {"error": "Too many pending logins; try again shortly"})
            return

        sign_in_url = f"{origin}/auth/login/{sess.login_id}"
        cookie = f"login_id={sess.login_id}; Path=/auth; HttpOnly; SameSite=Lax"
        if origin.startswith("https://"):
            cookie += "; Secure"

        # Return 302 with Location so curl's %{redirect_url} works on older
        # Windows curl builds (< 7.84, which lack %header{...}). Without -L,
        # curl does not follow the redirect and still saves the cookie.
        self.send_response(302)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Location", sign_in_url)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_auth_wait(self):
        jar = SimpleCookie()
        jar.load(self.headers.get("Cookie", ""))
        morsel = jar.get("login_id")
        login_id = morsel.value.strip() if morsel else ""
        sess = get_pending_login(login_id) if login_id else None
        if sess is None:
            self._send_json(400, {"error": "Missing or expired login session"})
            return

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            # Keep proxies from timing out before the user finishes signing in.
            self._write_chunk(b" ")

            completed = sess.event.wait(timeout=LOGIN_TTL_SECONDS)
            if completed and sess.api_key:
                self._write_chunk(f"{sess.api_key}\n".encode("utf-8"))
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except BrokenPipeError:
            pass
        finally:
            remove_pending_login(sess)

    def _handle_auth_login(self, login_id: str):
        sess = get_pending_login(login_id)
        if sess is None:
            self._send_html(404, "Login expired", "This sign-in link has expired. Run `opencode auth login` again.")
            return

        params = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": OIDC_CLIENT_ID,
                "redirect_uri": f"{sess.origin}/auth/callback",
                "scope": "openid email profile",
                "state": sess.state,
            }
        )
        location = f"{OIDC_AUTHORIZE_URL}?{params}"
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_auth_callback(self, query: dict[str, list[str]]):
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        oidc_error = (query.get("error") or [""])[0]

        sess = pop_login_by_state(state) if state else None
        if sess is None:
            self._send_html(400, "Invalid login", "This sign-in request is invalid or has already been used.")
            return

        if oidc_error or not code:
            sess.error = oidc_error or "Missing authorization code"
            sess.event.set()
            self._send_html(400, "Sign-in cancelled", f"Authentication did not complete ({sess.error}).")
            return

        try:
            token_body = urllib.parse.urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": f"{sess.origin}/auth/callback",
                    "client_id": OIDC_CLIENT_ID,
                    "client_secret": OIDC_CLIENT_SECRET,
                }
            ).encode("utf-8")
            token_resp = fetch_json(
                OIDC_TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=token_body,
                timeout=10.0,
            )
            access_token = token_resp.get("access_token")
            if not access_token:
                raise RuntimeError("Authentik did not return an access token")

            userinfo = fetch_json(
                OIDC_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10.0,
            )
            username = str(
                userinfo.get("preferred_username")
                or userinfo.get("username")
                or userinfo.get("nickname")
                or ""
            ).strip()
            if not username:
                raise RuntimeError("Authentik profile did not include a username")

            user = find_litellm_user(username)
            if user is None:
                sess.error = f"No LiteLLM account for {username}"
                sess.event.set()
                self._send_html(
                    403,
                    "No LiteLLM account",
                    f"Signed in as {username}, but no matching LiteLLM user account was found.",
                )
                return

            sess.api_key = mint_litellm_key(user, username)
            sess.event.set()
            self._send_html(
                200,
                "Signed in to OpenCode",
                f"Signed in as {user['user_id']}. You can close this tab and return to OpenCode.",
            )
        except Exception as err:
            sess.error = str(err)
            sess.event.set()
            self._send_html(502, "Sign-in failed", f"Could not finish sign-in: {err}")

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/.well-known/opencode":
            origin = self._request_origin()
            # Two-step curl with an in-memory cookie (-b "") so Windows, macOS,
            # and Linux all print just the sign-in URL to stderr without -v noise
            # or temp files, then wait for the browser login to finish.
            manifest = {
                "auth": {
                    "command": [
                        "curl",
                        "-fsS",
                        "-b",
                        "",
                        "-w",
                        LOGIN_WRITE_OUT,
                        f"{origin}/auth/init",
                        "--next",
                        "-fsSN",
                        "-b",
                        "",
                        f"{origin}/auth/wait",
                    ],
                    "env": KEY_ENV_VAR,
                },
                "remote_config": {
                    "url": f"{origin}/config.json",
                    "headers": {
                        "Authorization": f"Bearer {{env:{KEY_ENV_VAR}}}",
                    },
                },
            }
            self._send_json(200, manifest)
            return

        if path == "/auth/init":
            self._handle_auth_init()
            return

        if path == "/auth/wait":
            self._handle_auth_wait()
            return

        if path.startswith("/auth/login/"):
            login_id = path[len("/auth/login/"):].strip("/")
            self._handle_auth_login(login_id)
            return

        if path == "/auth/callback":
            self._handle_auth_callback(urllib.parse.parse_qs(parsed.query))
            return

        if path == "/config.json":
            auth_header = self.headers.get("Authorization", "")
            token = ""
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()

            # Reject missing or malformed tokens before touching LiteLLM.
            if not token.startswith("sk-"):
                self._send_json(401, {"error": "Missing or invalid LiteLLM API key"})
                return

            try:
                litellm_resp = fetch_json(
                    f"{LITELLM_URL}/model/info",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=5.0,
                )
            except urllib.error.HTTPError as err:
                self._send_json(err.code, {"error": f"LiteLLM returned HTTP {err.code}"})
                return
            except Exception as err:
                self._send_json(502, {"error": f"Failed to reach LiteLLM: {err}"})
                return

            spark_models = get_loaded_spark_models()
            models = build_models(litellm_resp.get("data") or [], spark_models)

            config = {
                "provider": {
                    PROVIDER_ID: {
                        "npm": "@ai-sdk/openai-compatible",
                        "name": PROVIDER_NAME,
                        "options": {
                            "baseURL": LITELLM_PUBLIC_BASE_URL,
                            "apiKey": token,
                            # Let long cold prefills and reasoning decodes finish without
                            # hitting OpenCode's 5-minute defaults, while matching LiteLLM's
                            # 900 s idle timeout.
                            "timeout": False,
                            "headerTimeout": 900000,
                            "chunkTimeout": 900000,
                        },
                        "models": models,
                    }
                }
            }
            self._send_json(200, config)
            return

        self._send_json(404, {"error": "Not found"})


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()

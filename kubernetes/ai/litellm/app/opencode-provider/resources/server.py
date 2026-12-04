"""Serves OpenCode's /.well-known/opencode manifest and a live model catalog.

When OpenCode starts up, it fetches /.well-known/opencode, then requests
/config.json with the user's LiteLLM key. We ask LiteLLM which models that key
can use, check the DGX Sparks to see which local model is actually loaded right
now, and return a ready-to-use OpenCode provider block.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import ssl
import urllib.error
import urllib.request

PORT = int(os.environ.get("PORT", "8080"))
LITELLM_URL = os.environ.get("LITELLM_URL", "http://litellm.ai.svc.cluster.local:4000").rstrip("/")
LITELLM_PUBLIC_BASE_URL = os.environ.get("LITELLM_PUBLIC_BASE_URL", "http://litellm/v1").rstrip("/")
SPARK_URL = os.environ.get("SPARK_URL", "http://dgx-spark.ai.svc.cluster.local:8888").rstrip("/")
SPARK_API_BASE_MATCH = os.environ.get("SPARK_API_BASE_MATCH", "dgx-spark")
FALLBACK_LITELLM_KEY = os.environ.get("FALLBACK_LITELLM_KEY", "").strip()
PROVIDER_ID = os.environ.get("PROVIDER_ID", "solon")
PROVIDER_NAME = os.environ.get("PROVIDER_NAME", "Saul's Homelab")
KEY_ENV_VAR = os.environ.get("KEY_ENV_VAR", "SOLON_LITELLM_KEY")
INSECURE_TLS = os.environ.get("INSECURE_TLS", "false").lower() == "true"

DEFAULT_SPARK_OUTPUT_LIMIT = 32768
DEFAULT_CLOUD_OUTPUT_LIMIT = 16384


def _ssl_context():
    if INSECURE_TLS:
        return ssl._create_unverified_context()
    return None


def fetch_json(url: str, headers: dict[str, str] | None = None, timeout: float = 5.0):
    req = urllib.request.Request(url, headers=headers or {})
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
        if is_spark:
            if spark_models:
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
        tool_call = bool(info.get("supports_function_calling", True))
        vision = bool(spark_caps.get("vision") if spark_entry else info.get("supports_vision", False))
        reasoning = bool(spark_caps.get("reasoning") if spark_entry else info.get("supports_reasoning", False))

        entry: dict = {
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
        models[model_name] = entry

    return models


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Keep container logs concise; skip health-check noise.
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

    def _request_origin(self) -> str:
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or f"127.0.0.1:{PORT}"
        return f"{proto}://{host}"

    def do_GET(self):
        if self.path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/.well-known/opencode":
            # OpenCode requires an auth.command that prints a non-empty string.
            # Using `opencode --version` works on Windows, macOS and Linux without
            # any extra tools, while the user's real LiteLLM key comes from their
            # SOLON_LITELLM_KEY environment variable or local opencode.json.
            manifest = {
                "auth": {
                    "command": ["opencode", "--version"],
                    "env": "_SOLON_WELLKNOWN",
                },
                "remote_config": {
                    "url": f"{self._request_origin()}/config.json",
                    "headers": {
                        "Authorization": f"Bearer {{env:{KEY_ENV_VAR}}}",
                    },
                },
            }
            self._send_json(200, manifest)
            return

        if self.path == "/config.json":
            auth_header = self.headers.get("Authorization", "")
            token = ""
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()

            effective_key = token or FALLBACK_LITELLM_KEY
            if not effective_key:
                self._send_json(401, {"error": "Missing LiteLLM API key"})
                return

            try:
                litellm_resp = fetch_json(
                    f"{LITELLM_URL}/model/info",
                    headers={"Authorization": f"Bearer {effective_key}"},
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
                            "apiKey": f"{{env:{KEY_ENV_VAR}}}",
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

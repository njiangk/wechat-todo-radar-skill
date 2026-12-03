"""Stdlib adapter for the radar's isolated NousResearch Hermes analysis runtime."""

import json
import math
import os
from pathlib import Path
import signal
import subprocess
import urllib.request


MODEL = os.environ.get("HERMES_MODEL", "your-provider/your-model")
BASE_URL = os.environ.get("HERMES_BASE_URL", "https://api.example.com/v1")
ROOT = Path(__file__).resolve().parent
RUNTIME = Path(os.environ.get("WECHAT_HERMES_RUNTIME", str(Path.home() / ".local" / "share" / "wechat-hermes"))).expanduser().resolve()
PYTHON = RUNTIME / "venv" / "bin" / "python"
WORKER = ROOT / "hermes_worker.py"
HERMES_HOME = RUNTIME / "home"
KEY_FILE = ROOT / "ai_key"


class HermesError(RuntimeError):
    """A sanitized failure; provider bodies, prompts and credentials are never included."""


class HermesTimeoutError(HermesError, TimeoutError):
    """A timed-out analysis that callers may retry with less context."""


class HermesJSONError(HermesError, ValueError):
    """A malformed model response eligible for the existing JSON retry."""


def available() -> bool:
    """Check local prerequisites without reading or exposing the credential."""
    try:
        return (PYTHON.is_file() and os.access(PYTHON, os.X_OK)
                and WORKER.is_file() and (HERMES_HOME / "config.yaml").is_file()
                and (RUNTIME / "hermes-agent" / "run_agent.py").is_file()
                and KEY_FILE.is_file() and KEY_FILE.stat().st_size > 0)
    except OSError:
        return False


def _worker_env() -> dict:
    # Keep OS/TLS/proxy settings, but never inherit a personal Hermes profile,
    # unrelated provider keys, plugin flags, Python paths or gateway credentials.
    names = ("HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "LC_ALL",
             "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
             "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
             "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")
    env = {name: os.environ[name] for name in names if name in os.environ}
    # Hermes intentionally uses explicit env proxies. Bridge macOS system proxy
    # discovery only when the service has no explicit proxy environment.
    if not any(env.get(name) for name in names if name.lower() in
               ("https_proxy", "http_proxy", "all_proxy")):
        for scheme, value in urllib.request.getproxies().items():
            if scheme in ("http", "https", "all", "no") and value:
                env[scheme.upper() + "_PROXY"] = value
    env.update(HERMES_HOME=str(HERMES_HOME), HERMES_SAFE_MODE="1",
               WECHAT_HERMES_RUNTIME=str(RUNTIME),
               HERMES_IGNORE_RULES="1", HERMES_ENABLE_PROJECT_PLUGINS="0",
               PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
               TOKENIZERS_PARALLELISM="false")
    return env


def chat(system: str, user: str, as_json: bool, timeout=60) -> str:
    """Analyze one prompt through real Hermes, with no model-accessible tools.

    A fresh isolated process owns each request. The existing API credential and
    prompts travel through private stdin, never through command-line arguments.
    The wall-clock timeout includes imports and kills the owned process group.
    """
    if not isinstance(system, str) or not isinstance(user, str):
        raise TypeError("Hermes prompts must be strings")
    if not isinstance(as_json, bool):
        raise TypeError("as_json must be a boolean")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Hermes timeout must be a positive finite number")
    if not available():
        raise HermesError("Hermes runtime or API credential is unavailable")
    try:
        api_key = KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        raise HermesError("Hermes API credential cannot be read") from None
    if not api_key:
        raise HermesError("Hermes API credential is empty")
    payload = json.dumps({"system": system, "user": user, "as_json": as_json,
                          "timeout": timeout, "api_key": api_key,
                          "model": MODEL, "base_url": BASE_URL}, ensure_ascii=False)
    try:
        process = subprocess.Popen(
            [str(PYTHON), "-I", str(WORKER)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", cwd=str(HERMES_HOME), env=_worker_env(),
            start_new_session=True,
        )
    except OSError:
        raise HermesError("Hermes worker could not start") from None
    try:
        stdout, _ = process.communicate(payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise HermesTimeoutError("Hermes analysis timed out") from None
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise
    finally:
        api_key = payload = ""
    try:
        result = json.loads(stdout)
    except (ValueError, TypeError):
        raise HermesError("Hermes worker returned an invalid response") from None
    if not isinstance(result, dict):
        raise HermesError("Hermes worker returned an invalid response")
    if process.returncode or result.get("ok") is not True:
        codes = {"dependency", "configuration", "tool_blocked", "provider",
                 "authentication", "rate_limit", "connection", "timeout",
                 "empty_response", "invalid_json", "incomplete"}
        code = result.get("error")
        code = code if isinstance(code, str) and code in codes else "provider"
        error_type = {"timeout": HermesTimeoutError, "invalid_json": HermesJSONError}.get(code, HermesError)
        raise error_type("Hermes analysis failed: " + code)
    response = result.get("text")
    if not isinstance(response, str) or not response.strip():
        raise HermesError("Hermes returned an empty response")
    if as_json:
        try:
            json.loads(response)
        except ValueError:
            raise HermesJSONError("Hermes returned invalid JSON") from None
    return response

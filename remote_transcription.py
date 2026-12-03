"""Cancellable stdlib HTTP client for the trusted-VPN transcription server."""

import json
import http.client
from pathlib import Path
import sys
import urllib.parse

from process_utils import run_command
from transcription_protocol import MAX_AUDIO_BYTES, make_request, validate_response


class RemoteError(RuntimeError):
    def __init__(self, message, retry_after=None, retryable=True):
        super().__init__(message)
        self.retry_after = retry_after
        self.retryable = retryable


def validate_url(url):
    if not isinstance(url, str):
        raise ValueError("server_url must be a URL")
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("server_url must be http(s)://VPN-HOST:PORT (no credentials/query/fragment)")
    try:
        parsed.port
    except ValueError:
        raise ValueError("Invalid transcription server port") from None
    return url.rstrip("/")


def http_json(url, payload=None, timeout=120, connect_timeout=5):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Expected an HTTP(S) transcription endpoint")
    connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parsed.hostname, parsed.port, timeout=connect_timeout)
    try:
        connection.connect()
        # A connection gets only a short timeout. Once connected, allow the
        # larger inference timeout while the server computes and returns text.
        connection.sock.settimeout(timeout)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        connection.request(
            "GET" if payload is None else "POST", path,
            body=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "FRSRecorder/1"},
        )
        response = connection.getresponse()
        maximum = 4 * 1024 * 1024 if 200 <= response.status < 300 else 4096
        body = response.read(maximum + 1)
        if len(body) > maximum:
            raise ValueError("Transcription response exceeds size limit")
        if 200 <= response.status < 300:
            return json.loads(body)
        retry = None
        try:
            retry = min(300, max(1, float(response.getheader("Retry-After", ""))))
        except (TypeError, ValueError):
            pass
        detail = ""
        try:
            value = json.loads(body)
            if isinstance(value, dict) and isinstance(value.get("error"), str):
                detail = ": " + value["error"][:500]
        except Exception:
            pass
        # Redirects are errors, never followed with private radio audio.
        raise RemoteError(f"Transcription server HTTP {response.status}{detail}", retry,
                          retryable=response.status not in (400, 413, 415, 422))
    finally:
        connection.close()


def transcribe(source, config, stop):
    # A short-lived transport subprocess makes DNS/socket waits cancellable by
    # the existing process runner, without hanging Ctrl+C or the whole stack.
    output = run_command([
        sys.executable, str(Path(__file__).resolve()), str(source),
        config["server_url"], config["language"], config["prompt"],
        str(config["remote_timeout_seconds"]), str(config.get("remote_connect_timeout_seconds", 5)),
    ], stop, config["remote_timeout_seconds"] + config.get("remote_connect_timeout_seconds", 5) + 5)
    value = json.loads(output)
    if not value.get("ok"):
        raise RemoteError(value.get("error", "Remote transcription failed"),
                          value.get("retry_after"), value.get("retryable", True))
    return value["result"]["text"]


def check(config):
    url = config["server_url"]
    health = http_json(url + "/health", timeout=10)
    if not isinstance(health, dict) or health.get("version") != 1 or health.get("status") != "ready":
        raise ValueError("Server is not ready or uses an incompatible protocol")
    prompt = http_json(url + "/v1/check-prompt",
                       {"language": config["language"], "prompt": config["prompt"]}, timeout=10)
    if not prompt.get("within_budget"):
        raise ValueError(f"Prompt has {prompt.get('tokens')} tokens; server limit is {prompt.get('limit')}")
    return health, prompt


def main():
    try:
        source, url, language, prompt, timeout, connect_timeout = sys.argv[1:]
        path = Path(source)
        if path.stat().st_size > MAX_AUDIO_BYTES:
            raise ValueError("MP3 exceeds the 25 MiB upload limit")
        with path.open("rb") as stream:
            audio = stream.read(MAX_AUDIO_BYTES + 1)
        request = make_request(audio, language, prompt)
        result = validate_response(http_json(
            validate_url(url) + "/v1/transcribe", request, float(timeout), float(connect_timeout),
        ), request)
        print(json.dumps({"ok": True, "result": result}))
    except Exception as exc:
        # Transport errors include DNS, reset connections, truncated responses,
        # and timeouts. Keep stdout machine-readable even on these failures.
        message = str(exc) if isinstance(exc, (RemoteError, ValueError)) else type(exc).__name__
        print(json.dumps({"ok": False, "error": message,
                          "retry_after": getattr(exc, "retry_after", None),
                          "retryable": getattr(exc, "retryable", True)}))


if __name__ == "__main__":
    main()

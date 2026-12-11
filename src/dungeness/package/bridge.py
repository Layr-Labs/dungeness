"""Stateless HTTP-to-file-RPC bridge (stateless-evaluator-v1) and harness CLI.

The bridge container runs exclusively on `--internal` `problem_internal` with
network alias `dev-scorer`. It holds no external network bridge, no `/usage`
mount, no credentials, no secrets, and no Docker socket; it forwards opaque
candidate uploads from `gateway_evaluator.py` over a private bind-mounted
file-RPC channel (`/run/openrsi-eval-channel`) using O_NOFOLLOW and 32-hex
request IDs, propagating HTTP disconnects as cancellation markers.
"""
from __future__ import annotations

BRIDGE_PORT = 8090

BRIDGE_SCRIPT = r'''#!/usr/bin/env python3
"""Thin stateless-evaluator-v1 HTTP-to-file-RPC bridge on problem_internal."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import socket
import stat
import time
import urllib.parse
import uuid

SIDECAR_CONTRACT = "stateless-evaluator-v1"
ALLOWED_CONTENT_TYPES = frozenset({
    "application/x-tar",
    "application/octet-stream",
})
REQ_ID_RE = re.compile(r"[0-9a-f]{32}")
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_FILENAME_CHARS = 512


def _read_regular(path: Path, limit: int) -> bytes | None:
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(limit + 1)
        return raw if len(raw) <= limit else None
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _unlink_regular(path: Path) -> None:
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, 0o600)
            stream.write(data)
            stream.flush()
        tmp.replace(path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _client_disconnected(conn) -> bool:
    if conn is None:
        return False
    try:
        ready, _, _ = select.select([conn], [], [], 0)
        if not ready:
            return False
        peek = conn.recv(1, socket.MSG_PEEK)
        return peek == b""
    except (TypeError, ValueError):
        return False
    except OSError:
        return True


def make_handler(channel: Path, max_bytes: int):
    requests_dir = channel / "requests"
    responses_dir = channel / "responses"
    cancel_dir = channel / "cancel"
    shutdown_path = channel / "shutdown"

    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def _send_json(self, status_code: int, payload: dict) -> None:
            encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(encoded)
            self.wfile.flush()

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/healthz" and not parsed.query:
                self._send_json(200, {"status": "ok", "contract": SIDECAR_CONTRACT})
                return
            self._send_json(404, {"error": "Not found."})

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/score":
                self._send_json(404, {"error": "Not found."})
                return
            if parsed.query:
                self._send_json(400, {"error": "Evaluator requests do not accept query parameters."})
                return
            if shutdown_path.exists():
                self._send_json(503, {"error": "Evaluator bridge is shutting down."})
                return

            content_type = (
                (self.headers.get("Content-Type") or "application/octet-stream")
                .partition(";")[0]
                .strip()
                .lower()
            ) or "application/octet-stream"
            if content_type not in ALLOWED_CONTENT_TYPES:
                self._send_json(400, {"error": "Unsupported candidate content-type."})
                return

            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                self._send_json(400, {"error": "Content-Length header is required."})
                return
            try:
                content_length = int(raw_length)
            except ValueError:
                self._send_json(400, {"error": "Invalid Content-Length header."})
                return
            if not 0 < content_length <= max_bytes:
                self._send_json(400, {"error": "missing or oversized candidate"})
                return

            body = self.rfile.read(content_length)
            if len(body) != content_length:
                self._send_json(400, {"error": "Incomplete candidate body."})
                return

            filename = self.headers.get("X-Candidate-Filename")
            if filename is not None:
                filename = filename.strip()
                if not filename:
                    filename = None
                elif len(filename) > MAX_FILENAME_CHARS:
                    self._send_json(400, {"error": "Invalid candidate filename header."})
                    return

            req_id = uuid.uuid4().hex
            if not REQ_ID_RE.fullmatch(req_id):
                self._send_json(500, {"error": "Invalid request identifier."})
                return

            body_path = requests_dir / f"{req_id}.body"
            meta_path = requests_dir / f"{req_id}.json"
            resp_path = responses_dir / f"{req_id}.json"
            cancel_path = cancel_dir / req_id

            try:
                _atomic_write(body_path, body)
                meta = {"req_id": req_id, "content_type": content_type}
                if filename is not None:
                    meta["filename"] = filename
                _atomic_write(meta_path, json.dumps(meta, separators=(",", ":")).encode("utf-8"))
            except OSError:
                _unlink_regular(body_path)
                _unlink_regular(meta_path)
                self._send_json(502, {"error": "Failed to dispatch evaluation request."})
                return

            try:
                while True:
                    raw_resp = _read_regular(resp_path, MAX_RESPONSE_BYTES)
                    if raw_resp is not None:
                        _unlink_regular(resp_path)
                        try:
                            envelope = json.loads(raw_resp)
                            status_code = int(envelope.get("status_code", 502))
                            payload = envelope.get("body")
                            if not isinstance(payload, dict):
                                raise ValueError
                        except (ValueError, TypeError):
                            self._send_json(502, {"error": "Invalid host evaluator response."})
                            return
                        try:
                            self._send_json(status_code, payload)
                        except OSError:
                            pass
                        return

                    if _client_disconnected(self.connection):
                        try:
                            _atomic_write(cancel_path, b"cancelled\n")
                        except OSError:
                            pass
                        return

                    if shutdown_path.exists():
                        try:
                            _atomic_write(cancel_path, b"shutdown\n")
                        except OSError:
                            pass
                        try:
                            self._send_json(503, {"error": "Evaluator bridge is shutting down."})
                        except OSError:
                            pass
                        return

                    time.sleep(0.025)
            finally:
                _unlink_regular(resp_path)

    return BridgeHandler


def main() -> None:
    port = int(os.environ.get("OPENRSI_EVAL_PORT", "8090"))
    channel = Path(os.environ["OPENRSI_EVAL_CHANNEL"])
    max_bytes = int(os.environ.get("OPENRSI_EVAL_MAX_BYTES", str(32 * 1024 * 1024)))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(channel, max_bytes))
    server.daemon_threads = True
    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
'''


EVALUATE_CLI = r'''#!/usr/bin/env python3
"""Submit a candidate to the gateway-mediated interactive evaluator."""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import urllib.error
import urllib.request


def resolve_client_timeout(environ=None) -> float | None:
    """Resolve HTTP timeout from run-scoped env without a hardcoded 4-hour cap."""
    env = os.environ if environ is None else environ
    raw = env.get("OPENRSI_EVALUATE_TIMEOUT_SECONDS", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    raw_agent = env.get("DUNGENESS_AGENT_TIMEOUT_SEC", "").strip()
    if raw_agent:
        try:
            value = float(raw_agent)
            if value > 0:
                return value + 600.0
        except ValueError:
            pass
    return None


def pack_candidate(source: Path, candidate_root: Path | None = None) -> tuple[bytes, str]:
    """Pack a candidate file or directory into an uncompressed tar preserving filename."""
    if source.is_file():
        arcname = source.name
        if candidate_root is not None:
            try:
                rel = source.resolve().relative_to(candidate_root.resolve())
                if rel.parts:
                    arcname = rel.as_posix()
            except ValueError:
                pass
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            tar.add(source, arcname=arcname)
        return buffer.getvalue(), "application/x-tar"
    if source.is_dir():
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            tar.add(source, arcname=".")
        return buffer.getvalue(), "application/x-tar"
    raise SystemExit(f"evaluate: candidate not found: {source}")


def main() -> None:
    base_url = (
        os.environ.get("OPENRSI_EVALUATE_URL")
        or os.environ.get("DEV_SCORER_URL")
        or "http://gateway:8080/evaluator"
    ).rstrip("/")
    parser = argparse.ArgumentParser(
        prog="evaluate",
        description="Score a candidate via the Dungeness gateway-mediated evaluator.",
    )
    parser.add_argument("solution", nargs="?", default=os.environ.get("CANDIDATE_PATH"))
    parser.add_argument("--json", action="store_true", help="Print evaluator response as JSON.")
    parser.add_argument("--status", action="store_true", help="Query evaluator status and exit.")
    args = parser.parse_args()

    if args.status:
        try:
            with urllib.request.urlopen(base_url + "/status", timeout=10) as response:
                result = json.loads(response.read())
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise SystemExit(f"evaluate: cannot query status: {error}") from error
        print(json.dumps(result, indent=2, sort_keys=True))
        return

    if not args.solution:
        raise SystemExit("evaluate: no candidate path (set CANDIDATE_PATH or pass one)")
    source = Path(args.solution)
    candidate_env = os.environ.get("CANDIDATE_PATH")
    candidate_root = Path(candidate_env) if candidate_env else None
    data, content_type = pack_candidate(source, candidate_root=candidate_root)

    request = urllib.request.Request(
        base_url + "/score",
        data=data,
        headers={"Content-Type": content_type},
        method="POST",
    )
    timeout = resolve_client_timeout()
    try:
        open_kwargs = {"timeout": timeout} if timeout is not None else {}
        with urllib.request.urlopen(request, **open_kwargs) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as error:
        sys.stderr.write(error.read().decode("utf-8", "replace") + "\n")
        raise SystemExit(1) from error
    except urllib.error.URLError as error:
        raise SystemExit(f"evaluate: cannot reach evaluator: {error}") from error

    if args.json:
        print(json.dumps(result, sort_keys=True))
        return

    status = result.get("status")
    if status and status != "ok":
        print(f"status: {status}")
        if result.get("reason"):
            print(f"reason: {result['reason']}")
        detail = result.get("detail")
        if detail:
            sys.stderr.write(detail.rstrip() + "\n")
    print(f"score: {result.get('score')}")
    remaining = result.get("submissions_remaining")
    if remaining is not None:
        print(f"submissions remaining: {remaining}")
    if result.get("note"):
        print(f"note: {result['note']}")


if __name__ == "__main__":
    main()
'''

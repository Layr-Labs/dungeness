"""Stateless HTTP-to-file-RPC bridge (stateless-evaluator-v1) and harness CLI.

The bridge runs exclusively on --internal problem_internal (alias dev-scorer)
with no external network bridge, no /usage mount, no credentials, and no Docker
socket; it forwards opaque candidate bytes from gateway_evaluator.py over
/run/openrsi-eval-channel using O_NOFOLLOW and 32-hex request IDs.
"""
from __future__ import annotations

BRIDGE_PORT = 8090

BRIDGE_SCRIPT = r'''#!/usr/bin/env python3
"""Thin stateless-evaluator-v1 HTTP-to-file-RPC bridge on problem_internal."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json, os, re, select, socket, stat, time, urllib.parse, uuid
from pathlib import Path

SIDECAR_CONTRACT = "stateless-evaluator-v1"
ALLOWED_CONTENT_TYPES = frozenset({"application/x-tar", "application/octet-stream"})
REQ_ID_RE = re.compile(r"[0-9a-f]{32}")
MAX_RESPONSE_BYTES = 1024 * 1024


def _read_regular(path: Path, limit: int) -> bytes | None:
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        with os.fdopen(fd, "rb") as s:
            fd = None
            raw = s.read(limit + 1)
        return raw if len(raw) <= limit else None
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _unlink_regular(path: Path) -> None:
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as s:
            os.fchmod(fd, 0o600)
            s.write(data)
            s.flush()
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _disconnected(conn) -> bool:
    if conn is None:
        return False
    try:
        ready, _, _ = select.select([conn], [], [], 0)
        return bool(ready) and conn.recv(1, socket.MSG_PEEK) == b""
    except (TypeError, ValueError):
        return False
    except OSError:
        return True


def make_handler(channel: Path, max_bytes: int):
    req_dir, resp_dir, cancel_dir = channel / "requests", channel / "responses", channel / "cancel"
    shutdown_path = channel / "shutdown"

    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, fmt, *args): return

        def _send(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

        def do_GET(self):
            p = urllib.parse.urlsplit(self.path)
            if p.path == "/healthz" and not p.query:
                return self._send(200, {"status": "ok", "contract": SIDECAR_CONTRACT})
            self._send(404, {"error": "Not found."})

        def do_POST(self):
            p = urllib.parse.urlsplit(self.path)
            if p.path != "/score":
                return self._send(404, {"error": "Not found."})
            if p.query:
                return self._send(400, {"error": "Evaluator requests do not accept query parameters."})
            if shutdown_path.exists():
                return self._send(503, {"error": "Evaluator bridge is shutting down."})
            ctype = ((self.headers.get("Content-Type") or "application/octet-stream").partition(";")[0].strip().lower()) or "application/octet-stream"
            if ctype not in ALLOWED_CONTENT_TYPES:
                return self._send(400, {"error": "Unsupported candidate content-type."})
            try:
                length = int(self.headers.get("Content-Length") or "")
            except ValueError:
                return self._send(400, {"error": "Invalid Content-Length header."})
            if not 0 < length <= max_bytes:
                return self._send(400, {"error": "missing or oversized candidate"})
            body = self.rfile.read(length)
            if len(body) != length:
                return self._send(400, {"error": "Incomplete candidate body."})
            filename = (self.headers.get("X-Candidate-Filename") or "").strip() or None
            if filename is not None and len(filename) > 512:
                return self._send(400, {"error": "Invalid candidate filename header."})

            req_id = uuid.uuid4().hex
            if not REQ_ID_RE.fullmatch(req_id):
                return self._send(500, {"error": "Invalid request identifier."})
            body_path, meta_path = req_dir / f"{req_id}.body", req_dir / f"{req_id}.json"
            resp_path, cancel_path = resp_dir / f"{req_id}.json", cancel_dir / req_id
            try:
                _atomic_write(body_path, body)
                meta = {"req_id": req_id, "content_type": ctype, **({"filename": filename} if filename else {})}
                _atomic_write(meta_path, json.dumps(meta, separators=(",", ":")).encode("utf-8"))
            except OSError:
                _unlink_regular(body_path)
                _unlink_regular(meta_path)
                return self._send(502, {"error": "Failed to dispatch evaluation request."})

            try:
                while True:
                    raw = _read_regular(resp_path, MAX_RESPONSE_BYTES)
                    if raw is not None:
                        _unlink_regular(resp_path)
                        try:
                            env = json.loads(raw)
                            code, payload = int(env.get("status_code", 502)), env.get("body")
                            if not isinstance(payload, dict):
                                raise ValueError
                        except (ValueError, TypeError):
                            return self._send(502, {"error": "Invalid host evaluator response."})
                        try: self._send(code, payload)
                        except OSError: pass
                        return
                    if _disconnected(self.connection):
                        try: _atomic_write(cancel_path, b"cancelled\n")
                        except OSError: pass
                        return
                    if shutdown_path.exists():
                        try:
                            _atomic_write(cancel_path, b"shutdown\n")
                            self._send(503, {"error": "Evaluator bridge is shutting down."})
                        except OSError: pass
                        return
                    time.sleep(0.025)
            finally:
                _unlink_regular(resp_path)

    return BridgeHandler


def main() -> None:
    server = ThreadingHTTPServer(
        ("0.0.0.0", int(os.environ.get("OPENRSI_EVAL_PORT", "8090"))),
        make_handler(Path(os.environ["OPENRSI_EVAL_CHANNEL"]),
                     int(os.environ.get("OPENRSI_EVAL_MAX_BYTES", str(32 * 1024 * 1024)))),
    )
    server.daemon_threads = True
    try: server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt: pass
    finally: server.server_close()


if __name__ == "__main__":
    main()
'''


EVALUATE_CLI = r'''#!/usr/bin/env python3
"""Submit a candidate to the gateway-mediated interactive evaluator."""
from __future__ import annotations

import argparse, io, json, os, sys, tarfile, urllib.error, urllib.request
from pathlib import Path


def resolve_client_timeout(environ=None) -> float | None:
    """Resolve HTTP timeout from run-scoped env without a hardcoded 4-hour cap."""
    env = os.environ if environ is None else environ
    for key, bonus in (("OPENRSI_EVALUATE_TIMEOUT_SECONDS", 0.0), ("DUNGENESS_AGENT_TIMEOUT_SEC", 600.0)):
        raw = env.get(key, "").strip()
        if raw:
            try:
                value = float(raw)
                if value > 0:
                    return value + bonus
            except ValueError:
                pass
    return None


def pack_candidate(source: Path, candidate_root: Path | None = None) -> tuple[bytes, str]:
    """Pack a candidate file or directory into an uncompressed tar preserving filename."""
    if not source.exists():
        raise SystemExit(f"evaluate: candidate not found: {source}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        if source.is_file():
            arcname = source.name
            if candidate_root is not None:
                try:
                    rel = source.resolve().relative_to(candidate_root.resolve())
                    if rel.parts: arcname = rel.as_posix()
                except ValueError: pass
            tar.add(source, arcname=arcname)
        elif source.is_dir():
            tar.add(source, arcname=".")
        else:
            raise SystemExit(f"evaluate: unsupported candidate path: {source}")
    return buf.getvalue(), "application/x-tar"


def main() -> None:
    base_url = (os.environ.get("OPENRSI_EVALUATE_URL") or os.environ.get("DEV_SCORER_URL")
                or "http://gateway:8080/evaluator").rstrip("/")
    p = argparse.ArgumentParser(prog="evaluate")
    p.add_argument("solution", nargs="?", default=os.environ.get("CANDIDATE_PATH"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--status", action="store_true")
    args = p.parse_args()
    if args.status:
        try:
            with urllib.request.urlopen(base_url + "/status", timeout=10) as r:
                print(json.dumps(json.loads(r.read()), indent=2, sort_keys=True))
        except (urllib.error.URLError, OSError, ValueError) as err:
            raise SystemExit(f"evaluate: cannot query status: {err}") from err
        return
    if not args.solution:
        raise SystemExit("evaluate: no candidate path (set CANDIDATE_PATH or pass one)")
    cand_env = os.environ.get("CANDIDATE_PATH")
    data, ctype = pack_candidate(Path(args.solution), candidate_root=Path(cand_env) if cand_env else None)
    req = urllib.request.Request(base_url + "/score", data=data, headers={"Content-Type": ctype}, method="POST")
    timeout = resolve_client_timeout()
    try:
        with urllib.request.urlopen(req, **({"timeout": timeout} if timeout is not None else {})) as r:
            result = json.loads(r.read())
    except urllib.error.HTTPError as err:
        sys.stderr.write(err.read().decode("utf-8", "replace") + "\n")
        raise SystemExit(1) from err
    except urllib.error.URLError as err:
        raise SystemExit(f"evaluate: cannot reach evaluator: {err}") from err
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return
    if result.get("status") not in (None, "ok"):
        print(f"status: {result['status']}")
        if result.get("reason"): print(f"reason: {result['reason']}")
        if result.get("detail"): sys.stderr.write(result["detail"].rstrip() + "\n")
    print(f"score: {result.get('score')}")
    if result.get("submissions_remaining") is not None:
        print(f"submissions remaining: {result['submissions_remaining']}")
    if result.get("note"): print(f"note: {result['note']}")


if __name__ == "__main__":
    main()
'''

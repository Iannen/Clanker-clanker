#!/usr/bin/env -S python3 -B

import ipaddress
import json
import os
import sys
import traceback
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from backend.adapters import LinuxDiskAdapter, RuamelYamlParserAdapter
from backend.asset_ingestion import IngestionServiceImpl
from backend.render_pipeline import PromptServiceImpl
from backend.executor import ExecutorServiceImpl
from backend.controller import ROUTES, ClankController
from backend.core import ClankerAssets, PathTokens

_CODE_ROOT = Path(__file__).resolve().parent
_FRONTEND_DIR = _CODE_ROOT / "web-ui" / "frontend"
CONTAINER_BUILD = os.environ.get("CLANKER_CONTAINER_BUILD") == "1"
GPU_BOX_URL = os.environ.get(
    "CLANKER_GPU_BOX_URL",
    "https://gpu-box.tailca68f1.ts.net:8787",
)
BIND_HOST = os.environ.get("CLANKER_BIND_HOST", "127.0.0.1")
PORT = int(os.environ.get("CLANKER_PORT", "8787"))


class _Handler(SimpleHTTPRequestHandler):
    def __init__(self, controller: ClankController, *args, **kwargs):
        self.controller = controller
        super().__init__(*args, directory=str(_FRONTEND_DIR), **kwargs)
        

    def do_GET(self):
        parsed = urlsplit(self.path)
        entry = ROUTES.get(("GET", parsed.path))
        if entry:
            params = dict(parse_qs(parsed.query))
            status, ctype, body = entry(self.controller, params)
            self._write(status, ctype, body)
        else:
            super().do_GET()

    def do_POST(self):
        entry = ROUTES.get(("POST", self.path))
        if not entry:
            self._write(404, "text/plain", "Not Found")
            return
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else None
        if raw is None:
            # No body was sent – pass None so proxy_gpu can forward bodyless
            body = None
        else:
            try:
                body = json.loads(raw)
            except json.JSONDecodeError as ex:
                self._write(400, "text/plain", f"Malformed JSON body: {ex}")
                return
        status, ctype, resp = entry(self.controller, body)
        self._write(status, ctype, resp)


    def _write(self, status: int, ctype: str, body):
        if hasattr(body, 'read'):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            while chunk := body.read(1024):
                self.wfile.write(chunk)
                self.wfile.flush()
        elif isinstance(body, dict):
            encoded = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        elif isinstance(body, bytes):
            # A relayed box error arrives already encoded from HTTPError.read().
            # bytes has no .encode, so the str branch below would crash here.
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            encoded = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)


class ClankServer(ThreadingHTTPServer):
    def __init__(self, controller: ClankController, host: str = BIND_HOST, port: int = PORT):
        super().__init__(
            (host, port),
            lambda *a, **kw: _Handler(controller, *a, **kw),
        )
        self.host = host
        self.port = port

    def run(self):
        print(f"Clanker server listening on http://{self.host}:{self.port}")
        try:
            self.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.server_close()


def _resolve_asset_root(code_root: Path) -> Path:
    """The tree the asset token resolves against.

    Not gated on CONTAINER_BUILD: the image bakes the asset library, so a
    container with no asset mount is valid and must keep booting.
    """
    from_env = os.environ.get("CLANKER_ASSET_ROOT")
    if from_env:
        return Path(from_env).resolve()
    return code_root.parent.resolve()


def _resolve_projects_root(code_root: Path) -> Path:
    from_env = os.environ.get("CLANKER_PROJECTS_ROOT")
    if from_env:
        return Path(from_env).resolve()
    if CONTAINER_BUILD:
        raise SystemExit(
            "CLANKER_PROJECTS_ROOT is unset. Inside the container the projects "
            "root cannot be derived from the code root — mounting it at the "
            "filesystem root would serve a listing of '/'. Mount the projects "
            "tree and set CLANKER_PROJECTS_ROOT to it."
        )
    return code_root.parent.parent


def _is_loopback_host(host: str) -> bool:
    """Whether ``host`` names a loopback interface.

    Recognizes the forms this server documents — "127.0.0.1" and "localhost" —
    plus any other address in 127.0.0.0/8, since the whole range is loopback
    and the container cannot reach any of it.

    IPv6 loopback ("::1") is deliberately not recognized. Nothing elsewhere in
    this module binds a v6 address, and the deployment publishes v4 only, so
    widening the rule would assert about a case that never occurs here. The
    omission is recorded here rather than left silent.
    """
    if host == "localhost":
        return True
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        # Not an address at all — a hostname, an empty string, or something
        # malformed. Only literal loopback addresses are refused.
        return False
    return parsed.version == 4 and parsed.is_loopback


def _assert_bind_host(host: str) -> None:
    """Refuse a bind host no outside client can reach from inside the container.

    Gated on CONTAINER_BUILD: in an IDE or checkout run loopback is the correct
    default and refusing it would break the debug path.
    """
    if not CONTAINER_BUILD:
        return
    if _is_loopback_host(host):
        raise SystemExit(
            f"Refusing to serve: CLANKER_BIND_HOST is {host}, a loopback "
            "address. The container runs in its own network namespace, so a "
            "loopback bind is unreachable from the host even though the "
            "process looks healthy and the published port forwards to it. Set "
            "CLANKER_BIND_HOST to a non-loopback address such as 0.0.0.0 — "
            "compose publishes the container port to the host already."
        )


def _asset_canary_path(asset_root: Path) -> Path:
    """Derive the canary from a shipped asset path rather than restating it."""
    tokenized = ClankerAssets.Configs.sys_cfg.value
    prefix = PathTokens.ALIB + "/"
    if not tokenized.startswith(prefix):
        raise SystemExit(
            f"Asset path {tokenized} does not carry the {prefix.rstrip('/')} token; "
            "cannot derive the asset-root canary."
        )
    return asset_root / tokenized[len(prefix):]


def _assert_topology(code_root: Path, asset_root: Path, projects_root: Path) -> None:
    """Refuse a misconfigured topology before anything is bound or served."""
    if projects_root == Path("/"):
        raise SystemExit(
            f"Refusing to serve: projects root resolved to {projects_root}, the "
            "filesystem root. Set CLANKER_PROJECTS_ROOT to the directory holding "
            "your repositories."
        )
    if not projects_root.is_dir():
        raise SystemExit(
            f"Refusing to serve: projects root {projects_root} is not an existing "
            "directory."
        )
    if CONTAINER_BUILD and code_root.is_relative_to(projects_root):
        raise SystemExit(
            f"Refusing to serve: code root {code_root} is nested under projects "
            f"root {projects_root}. Inside the container the two trees must be "
            "disjoint — CLANKER_PROJECTS_ROOT must not point at the app tree."
        )
    canary = _asset_canary_path(asset_root)
    if not canary.is_file():
        raise SystemExit(
            f"Refusing to serve: asset-root canary {canary} is missing. The asset "
            f"root {asset_root} must mirror the repository layout, with "
            "content/a_lib/... beneath it. Check the asset mount or "
            "CLANKER_ASSET_ROOT."
        )


def main() -> None:
    asset_root = _resolve_asset_root(_CODE_ROOT)
    projects_root = _resolve_projects_root(_CODE_ROOT)
    _assert_topology(_CODE_ROOT, asset_root, projects_root)
    _assert_bind_host(BIND_HOST)

    files_adapter = LinuxDiskAdapter(
        asset_root=asset_root,
        projects_root=projects_root,
    )
    cfg_ingestor = RuamelYamlParserAdapter()

    ingestion = IngestionServiceImpl(files=files_adapter, cfg_ingestor=cfg_ingestor)
    prompt_service = PromptServiceImpl(files=files_adapter)
    executor = ExecutorServiceImpl(files=files_adapter, cfg_ingestor=cfg_ingestor)

    controller = ClankController(
        prompt_service=prompt_service,
        ingestion=ingestion,
        executor=executor,
        gpu_box_url=GPU_BOX_URL,
    )
    server = ClankServer(controller)
    server.run()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stderr.write(
            "".join(traceback.format_exception(
                type(sys.exc_info()[0]), sys.exc_info()[1], sys.exc_info()[2]
            ))
        )
        sys.exit(1)
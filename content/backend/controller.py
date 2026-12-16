import json
import urllib.request
from dataclasses import asdict
from typing import Any, Callable

from backend.core import engine_deps as d
from backend.asset_ingestion.stream_monitor import StreamMonitor

ROUTES: dict[tuple[str, str], Callable] = {}


def GET(path: str):
    def deco(fn):
        ROUTES[("GET", path)] = fn
        return fn
    return deco


def POST(path: str):
    def deco(fn):
        def wrapper(controller, body, _path=path):
            return fn(controller, body, _path)
        ROUTES[("POST", path)] = wrapper
        return fn
    return deco


class ManagedStream:
    def __init__(self, response, monitor: StreamMonitor):
        self.response = response
        self.monitor = monitor
        self._cut_off = False

    def read(self, size=-1):
        if self._cut_off:
            return b""
            
        chunk = self.response.read(size)
        if not chunk:
            self._cut_off = True
            return b""
            
        if self.monitor.process_chunk(chunk):
            print(f"Halting generation: detected {self.monitor.detected_tags}")
            self._cut_off = True
            self.response.close()
            return chunk
            
        return chunk


class ClankController:
    def __init__(self, prompt_service, ingestion, executor, gpu_box_url: str):
        self.prompt_service = prompt_service
        self.ingestion = ingestion
        self.executor = executor
        self.gpu_box_url = gpu_box_url

    @GET("/api/boot")
    def boot(self, params: dict) -> tuple[int, str, str | dict]:
        result = self.ingestion.get_projects_boot_map()
        return (200, "application/json", {dirname: asdict(boot_res) for dirname, boot_res in result.items()})

    @POST("/api/clankerize")
    def clankerize(self, body: dict, path: str) -> tuple[int, str, dict | str]:
        repo_name = body.get("repo_name")
        if not repo_name:
            return (400, "text/plain", "Missing 'repo_name'")
            
        result = self.ingestion.initialize_workspace(repo_name)
        return (200, "application/json", asdict(result))

    @POST("/api/render-prompt")
    def render_prompt(self, body: dict, path: str) -> tuple[int, str, dict | str]:
        try:
            repo_name, domain, prompt = self.ingestion.deserialize_domain_prompt(body)
        except ValueError as ex:
            return (400, "text/plain", str(ex))
        except Exception as ex:
            return (500, "text/plain", str(ex))

        try:
            result = self.prompt_service.render_from_entities(repo_name, domain, prompt)
            return (200, "application/json", asdict(result))
        except Exception as ex:
            return (500, "text/plain", str(ex))

    @POST("/api/ingest")
    def ingest(self, body: dict, path: str) -> tuple[int, str, dict]:
        try:
            repo_name, domain, prompt, tree, error_count = self.ingestion.process_message(body)
            call_result, updated_error_count = self.executor.execute(repo_name, domain, prompt, tree, error_count)
            harness_reply = self.prompt_service.generate_harness_reply(repo_name, call_result)
            
        except Exception as ex:
            return (500, "text/plain", f"Ingest failed: {ex}")

        # 4. Dispatch
        return (200, "application/json", {
            "harness_reply": harness_reply,
            "error_count": updated_error_count,
            "repo_name": repo_name,
            "domain": asdict(domain) if domain is not None else None,
            "prompt": asdict(prompt) if prompt is not None else None,
        })

    @POST("/v1/chat/completions")
    @POST("/api/mode/desktop")
    @POST("/api/mode/llama_cpp")
    @POST("/api/mode/strata")
    def proxy_gpu(self, body: dict | None, path: str) -> tuple[int, str, Any]:
        req_headers: dict[str, str] = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"

        req = urllib.request.Request(
            self.gpu_box_url + path,
            data=data,
            headers=req_headers,
            method="POST",
        )
        resp = urllib.request.urlopen(req)
        
        monitor = StreamMonitor()
        managed_stream = ManagedStream(resp, monitor)
        
        return (resp.status, resp.headers.get("Content-Type", "text/plain"), managed_stream)
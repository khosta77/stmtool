"""Local MCP stdio server exposing the shared stmtool service."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, TextIO

from stmtool import service
from stmtool.config import ManifestError
from stmtool.project import resolve_sdk_checkout
from stmtool.service import BuildRequest

TOOLS: list[dict[str, Any]] = [
    {
        "name": "stmtool_list_boards",
        "description": "List SDK board profiles and supported chips",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "stmtool_list_projects",
        "description": "List projects and apps under the server root",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "stmtool_describe",
        "description": "Describe selection and effective configuration with sources",
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string"}, "app": {"type": "string"}},
        },
    },
    {
        "name": "stmtool_validate",
        "description": "Validate manifests and configuration for a selection",
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string"}, "app": {"type": "string"}},
        },
    },
    {
        "name": "stmtool_doctor",
        "description": "Report host tools and SDK catalogs",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "stmtool_build",
        "description": "Build a project/app using the shared CLI build pipeline",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "app": {"type": "string"},
                "model": {"type": "string"},
                "timeout_s": {"type": "integer"},
                "cwd": {"type": "string"},
            },
        },
    },
    {
        "name": "stmtool_flash_plan",
        "description": "Validate artifact, address and programmer; read-only",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "app": {"type": "string"},
                "tool": {"type": "string"},
                "probe": {"type": "string"},
            },
            "required": ["probe"],
        },
    },
    {
        "name": "stmtool_flash",
        "description": "Execute a confirmed flash plan via the stlink programmer",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "app": {"type": "string"},
                "tool": {"type": "string"},
                "probe": {"type": "string"},
                "confirm": {"type": "boolean"},
            },
            "required": ["probe", "confirm"],
        },
    },
]


class McpServer:
    """Minimal JSON-RPC 2.0 MCP server with clean stdout and root confinement."""

    def __init__(
        self,
        root: Path,
        sdk_root: Path | None = None,
        docker_image: str = "ghcr.io/khosta77/stm32-sdk-build:latest",
        allow_write: bool = False,
    ) -> None:
        self.root = root.resolve()
        self.sdk_root = sdk_root
        self.context = service.ServiceContext(
            root=self.root,
            sdk_root=sdk_root,
            docker_image=docker_image,
            allow_write=allow_write,
        )

    def _default_sdk_root(self) -> Path:
        if self.sdk_root is not None:
            return self.sdk_root
        return resolve_sdk_checkout().path

    def _cwd(self, params: dict[str, Any]) -> Path:
        raw = params.get("cwd")
        if raw is None:
            return self.root
        candidate = Path(str(raw))
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = service.ensure_inside(self.root, candidate)
        return resolved

    def _tool_boards(self, _params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        return True, service.list_boards(self._default_sdk_root())

    def _tool_projects(self, _params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        return True, service.list_projects(self.root)

    def _tool_doctor(self, _params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        return True, service.doctor(self._default_sdk_root())

    def _tool_describe(self, params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        return True, service.describe(self._cwd(params), params.get("project"), params.get("app"))

    def _tool_validate(self, params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        return True, service.validate(
            self._cwd(params),
            params.get("project"),
            params.get("app"),
            sdk_root=self.context.sdk_root,
        )

    def _tool_build(self, params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        request = BuildRequest(
            project=params.get("project"),
            app_name=params.get("app"),
            model=params.get("model"),
            timeout_s=params.get("timeout_s"),
        )
        result = service.build(self.context, self._cwd(params), request)
        return result.get("status") in ("ok", "pass"), result

    def _tool_flash_plan(self, params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        plan = service.flash_plan(
            self.root,
            params.get("project"),
            params.get("app"),
            params.get("tool"),
            params.get("probe"),
        )
        return bool(plan.get("ok")), plan

    def _tool_flash(self, params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        if not self.context.allow_write:
            return False, {"ok": False, "error": "server started read-only"}
        plan = service.flash_plan(
            self.root,
            params.get("project"),
            params.get("app"),
            params.get("tool"),
            params.get("probe"),
        )
        result = service.flash_execute(plan, params.get("confirm"))
        return bool(result.get("ok")), result

    def _dispatch(self, name: str, params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        handlers = {
            "stmtool_list_boards": self._tool_boards,
            "stmtool_list_projects": self._tool_projects,
            "stmtool_doctor": self._tool_doctor,
            "stmtool_describe": self._tool_describe,
            "stmtool_validate": self._tool_validate,
            "stmtool_build": self._tool_build,
            "stmtool_flash_plan": self._tool_flash_plan,
            "stmtool_flash": self._tool_flash,
        }
        handler = handlers.get(name)
        if handler is None:
            return False, {"error": f"unknown tool: {name}"}
        return handler(params)

    def handle(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one JSON-RPC request; notifications return None."""
        method = request.get("method")
        request_id = request.get("id")
        if method == "notifications/initialized":
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "stmtool", "version": "local"},
                },
            }
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"tools": TOOLS},
            }
        if method == "tools/call":
            params = request.get("params", {})
            if not isinstance(params, dict):
                params = {}
            try:
                ok, payload = self._dispatch(
                    str(params.get("name", "")),
                    (
                        params.get("arguments", {})
                        if isinstance(params.get("arguments"), dict)
                        else {}
                    ),
                )
            except (ManifestError, ValueError, OSError, RuntimeError) as exc:
                ok, payload = False, {"error": str(exc)}
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, sort_keys=True)}],
                    "isError": not ok,
                },
            }
        if request_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    def serve(self, stdin: TextIO, stdout: TextIO) -> int:
        """Serve newline-delimited JSON-RPC until stdin closes."""
        for raw_line in stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                response: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                }
            else:
                response = (
                    self.handle(request)
                    if isinstance(request, dict)
                    else {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "invalid request"},
                    }
                )
            if response is not None:
                stdout.write(json.dumps(response, sort_keys=True) + "\n")
                stdout.flush()
        return 0

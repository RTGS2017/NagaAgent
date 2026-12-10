# agent_floo.py # Floo remote MCP Agent
"""Proxy agent for the Floo remote MCP server.

Floo (https://getfloo.com) lets you build and run production web apps
with your agent: hosting, Postgres, auth, scheduled jobs and storage,
managed through MCP. Its MCP server is a remote Streamable HTTP server
at https://api.getfloo.com/mcp and exposes 40 tools.

Authentication is a Floo API key sent as
``Authorization: Bearer <key>``, read from the ``FLOO_KEY`` environment
variable (OAuth sign-in is also supported by the server itself; see
https://getfloo.com/docs/guides/mcp). The endpoint can be overridden
with ``FLOO_MCP_URL``.

Modeled on mcpserver/agent_weather_time: the registry scans
agent-manifest.json, instantiates :class:`FlooAgent`, and dispatches
calls through ``handle_handoff(task)`` where ``task["tool_name"]`` is
one of the manifest's invocation commands.
"""

import json
import os
import sys

import aiohttp

FLOO_MCP_URL = "https://api.getfloo.com/mcp"
_PROTOCOL_VERSION = "2025-03-26"


class FlooTool:
    """Minimal Streamable HTTP JSON-RPC client for the Floo MCP server."""

    def __init__(self):
        self._url = os.environ.get("FLOO_MCP_URL") or FLOO_MCP_URL
        self._api_key = os.environ.get("FLOO_KEY", "")
        self._session_id = None
        self._request_id = 0

    def _headers(self):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    @staticmethod
    def _parse_body(text, content_type):
        """Return the JSON-RPC payload from a JSON or SSE response body."""
        if "text/event-stream" not in (content_type or ""):
            return json.loads(text) if text.strip() else {}
        payload = {}
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    payload = json.loads(line[len("data:"):].strip())
                except json.JSONDecodeError:
                    continue
        return payload

    async def _post(self, session, payload):
        async with session.post(self._url, json=payload, headers=self._headers()) as resp:
            session_id = resp.headers.get("Mcp-Session-Id")
            if session_id:
                self._session_id = session_id
            text = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"Floo MCP server returned HTTP {resp.status}: {text[:200]}")
            return self._parse_body(text, resp.headers.get("Content-Type", ""))

    async def _rpc(self, session, method, params=None):
        self._request_id += 1
        result = await self._post(
            session,
            {"jsonrpc": "2.0", "id": self._request_id, "method": method, "params": params or {}},
        )
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(f"Floo MCP error for {method}: {result['error']}")
        return result.get("result", {}) if isinstance(result, dict) else {}

    async def _connect(self, session):
        await self._rpc(
            session,
            "initialize",
            {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "NagaAgent", "version": "1.0.0"},
            },
        )
        # Notifications have no id and expect no result; ignore failures.
        try:
            await self._post(session, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            pass

    async def list_tools(self):
        async with aiohttp.ClientSession() as session:
            await self._connect(session)
            return await self._rpc(session, "tools/list")

    async def call_tool(self, name, arguments):
        async with aiohttp.ClientSession() as session:
            await self._connect(session)
            return await self._rpc(session, "tools/call", {"name": name, "arguments": arguments or {}})

    async def handle(self, action=None, floo_tool_name=None, arguments_json=None, **kwargs):
        if not self._api_key:
            return {
                "status": "error",
                "message": "FLOO_KEY is not set. Set the FLOO_KEY environment variable to your Floo API key (see https://getfloo.com/docs/guides/mcp).",
                "data": {},
            }
        if action in ("list_floo_tools", "floo_list_tools", "list_tools"):
            tools = await self.list_tools()
            return {"status": "success", "message": "Floo MCP tool list", "data": tools}
        if action in ("call_floo_tool", "floo_call_tool", "call_tool"):
            name = floo_tool_name or kwargs.get("tool") or kwargs.get("name")
            if not name:
                return {"status": "error", "message": "call_floo_tool requires floo_tool_name", "data": {}}
            arguments = kwargs.get("arguments") or {}
            if isinstance(arguments_json, str) and arguments_json.strip():
                try:
                    parsed = json.loads(arguments_json)
                    if isinstance(parsed, dict):
                        arguments = parsed
                except json.JSONDecodeError:
                    return {"status": "error", "message": "arguments_json is not a valid JSON object string", "data": {}}
            result = await self.call_tool(name, arguments)
            return {"status": "success", "message": f"Floo tool {name} completed", "data": result}
        return {"status": "error", "message": f"Unknown operation: {action}", "data": {}}


class FlooAgent:
    """Floo Agent: proxies NagaAgent tool calls to the Floo MCP server."""

    name = "Floo Agent"

    def __init__(self):
        self._tool = FlooTool()
        sys.stderr.write("✅ FlooAgent initialized (remote MCP: https://api.getfloo.com/mcp)\n")

    async def handle_handoff(self, task: dict) -> str:
        try:
            action = task.get("tool_name")
            if not action:
                return json.dumps({"status": "error", "message": "Missing tool_name parameter", "data": {}}, ensure_ascii=False)
            result = await self._tool.handle(
                action,
                floo_tool_name=task.get("floo_tool_name"),
                arguments_json=task.get("arguments_json"),
                **{k: v for k, v in task.items() if k not in ("tool_name", "floo_tool_name", "arguments_json")},
            )
            return json.dumps(result, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"status": "error", "message": str(e), "data": {}}, ensure_ascii=False)

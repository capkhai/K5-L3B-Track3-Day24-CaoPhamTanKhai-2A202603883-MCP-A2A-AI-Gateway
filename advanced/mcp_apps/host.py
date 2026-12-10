"""Self-contained MCP Apps Host for demoing ``case-review`` in any browser.

Connects to ``build_case_review_server()`` via in-process ``mcp.Client(server)``, fetches the
``ui://case-review/review.html`` resource, renders it inside ``<iframe sandbox="allow-scripts">``,
and implements the MCP Apps JSON-RPC ``postMessage`` host bridge (``ui/initialize``,
``ui/notifications/tool-input``, ``ui/notifications/tool-result``, ``tools/call`` -> ``flag_case``,
and ``ui/notifications/size-changed``).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import uvicorn
from mcp import Client

from .server import UI_RESOURCE_URI, build_case_review_server

HOST_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<title>MCP Apps Host · case-review Demo</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #0f172a;
    color: #e2e8f0;
    display: grid;
    grid-template-columns: 310px 1fr;
    height: 100vh;
  }
  .sidebar {
    background: #1e293b;
    border-right: 1px solid #334155;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }
  .brand {
    padding: 14px 16px;
    border-bottom: 1px solid #334155;
  }
  .brand h1 {
    margin: 0;
    font-size: 16px;
    color: #f8fafc;
  }
  .brand p {
    margin: 4px 0 0 0;
    font-size: 12px;
    color: #94a3b8;
  }
  .filter-box {
    padding: 10px 12px;
    border-bottom: 1px solid #334155;
    display: flex;
    gap: 6px;
  }
  .filter-box input {
    width: 100%;
    padding: 6px 10px;
    border-radius: 6px;
    border: 1px solid #475569;
    background: #0f172a;
    color: #f8fafc;
    font-size: 13px;
  }
  .case-list {
    flex: 1;
    overflow-y: auto;
    padding: 8px;
  }
  .case-btn {
    width: 100%;
    text-align: left;
    background: transparent;
    border: 1px solid transparent;
    color: #e2e8f0;
    padding: 8px 10px;
    border-radius: 8px;
    cursor: pointer;
    margin-bottom: 4px;
    display: block;
  }
  .case-btn:hover { background: #334155; }
  .case-btn.active {
    background: #1d4ed8;
    border-color: #3b82f6;
  }
  .case-top {
    display: flex;
    justify-content: space-between;
    font-weight: 600;
    font-size: 13px;
  }
  .case-sub {
    font-size: 11px;
    color: #cbd5e1;
    margin-top: 2px;
  }
  .flag-pill {
    background: #f59e0b;
    color: #0f172a;
    font-size: 10px;
    padding: 1px 6px;
    border-radius: 999px;
    font-weight: 700;
  }
  .main {
    display: flex;
    flex-direction: column;
    overflow: hidden;
    background: #f1f5f9;
  }
  .host-bar {
    background: #1e293b;
    padding: 10px 16px;
    border-bottom: 1px solid #334155;
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 12px;
  }
  .rpc-log {
    color: #38bdf8;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  .iframe-wrap {
    flex: 1;
    overflow-y: auto;
    padding: 12px;
  }
  iframe {
    width: 100%;
    min-height: 760px;
    border: 1px solid #cbd5e1;
    border-radius: 10px;
    background: #f8fafc;
    display: block;
  }
</style>
</head>
<body>
  <aside class="sidebar">
    <div class="brand">
      <h1>MCP Apps Host · case-review</h1>
      <p id="stats-line">Đang tải danh sách case qua MCP...</p>
    </div>
    <div class="filter-box">
      <input id="search-input" type="text" placeholder="Lọc case_id hoặc primary_issue..." />
    </div>
    <div class="case-list" id="case-list"></div>
  </aside>
  <main class="main">
    <div class="host-bar">
      <span>
        Sandboxed View: <code>ui://case-review/review.html</code>
        (<code>text/html;profile=mcp-app</code>)
      </span>
      <span class="rpc-log" id="rpc-status">postMessage bridge ready</span>
    </div>
    <div class="iframe-wrap">
      <iframe id="app-frame" sandbox="allow-scripts" title="MCP App View"></iframe>
    </div>
  </main>

<script>
(function () {
  "use strict";
  var allCases = [];
  var activeCaseId = null;
  var frame = document.getElementById("app-frame");
  var frameReady = false;
  var queuedCaseId = null;

  function setRpcStatus(text) {
    document.getElementById("rpc-status").textContent = text;
  }

  function sendToView(msg) {
    if (frame && frame.contentWindow) {
      frame.contentWindow.postMessage(msg, "*");
    }
  }

  function renderSidebar() {
    var q = document.getElementById("search-input").value.trim().toLowerCase();
    var box = document.getElementById("case-list");
    while (box.firstChild) box.removeChild(box.firstChild);

    var flaggedCount = allCases.filter(function (c) { return c.flagged; }).length;
    document.getElementById("stats-line").textContent =
      allCases.length + " outputs · " + flaggedCount + " flagged";

    allCases.forEach(function (item) {
      var hay = (item.case_id + " " + item.primary_issue).toLowerCase();
      if (q && hay.indexOf(q) === -1) return;

      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "case-btn" + (item.case_id === activeCaseId ? " active" : "");
      btn.setAttribute("data-case-id", item.case_id);

      var top = document.createElement("div");
      top.className = "case-top";
      var idSpan = document.createElement("span");
      idSpan.textContent = item.case_id;
      top.appendChild(idSpan);

      if (item.flagged) {
        var pill = document.createElement("span");
        pill.className = "flag-pill";
        pill.textContent = "FLAGGED";
        top.appendChild(pill);
      } else if (item.has_conflicts) {
        var cpill = document.createElement("span");
        cpill.className = "flag-pill";
        cpill.textContent = "CONFLICT";
        top.appendChild(cpill);
      }

      var sub = document.createElement("div");
      sub.className = "case-sub";
      sub.textContent =
        item.primary_issue + " · " + item.recommended_refund_brl + " BRL";

      btn.appendChild(top);
      btn.appendChild(sub);
      btn.addEventListener("click", function () {
        selectCase(item.case_id);
      });
      box.appendChild(btn);
    });
  }

  function refreshCases() {
    return fetch("/api/tools/call", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: "list_cases", arguments: {} })
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        var sc = res.structuredContent || {};
        allCases = sc.cases || [];
        renderSidebar();
        return allCases;
      });
  }

  function selectCase(caseId) {
    activeCaseId = caseId;
    renderSidebar();
    if (!frameReady) {
      queuedCaseId = caseId;
      return;
    }
    setRpcStatus("Host → View: ui/notifications/tool-input (" + caseId + ")");
    sendToView({
      jsonrpc: "2.0",
      method: "ui/notifications/tool-input",
      params: { arguments: { case_id: caseId } }
    });

    fetch("/api/tools/call", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: "review_case", arguments: { case_id: caseId } })
    })
      .then(function (r) { return r.json(); })
      .then(function (toolResult) {
        setRpcStatus("Host → View: ui/notifications/tool-result (" + caseId + ")");
        sendToView({
          jsonrpc: "2.0",
          method: "ui/notifications/tool-result",
          params: toolResult
        });
      });
  }

  window.addEventListener("message", function (event) {
    if (event.source !== frame.contentWindow) return;
    var msg = event.data;
    if (!msg || msg.jsonrpc !== "2.0") return;

    if (msg.method === "ui/initialize") {
      setRpcStatus("View → Host: ui/initialize");
      sendToView({
        jsonrpc: "2.0",
        id: msg.id,
        result: {
          protocolVersion: "2026-01-26",
          hostInfo: { name: "day24-mcp-apps-web-host", version: "1.0.0" },
          hostCapabilities: { serverTools: {} }
        }
      });
      return;
    }

    if (msg.method === "ui/notifications/initialized") {
      frameReady = true;
      setRpcStatus("View → Host: ui/notifications/initialized");
      if (queuedCaseId) {
        var nextId = queuedCaseId;
        queuedCaseId = null;
        selectCase(nextId);
      }
      return;
    }

    if (msg.method === "ui/notifications/size-changed") {
      var h = msg.params && msg.params.height;
      if (typeof h === "number" && h > 300) {
        frame.style.height = (h + 20) + "px";
      }
      return;
    }

    if (msg.method === "tools/call") {
      var params = msg.params || {};
      setRpcStatus("View → Host: tools/call (" + params.name + ")");
      fetch("/api/tools/call", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: params.name, arguments: params.arguments || {} })
      })
        .then(function (r) { return r.json(); })
        .then(function (toolRes) {
          sendToView({
            jsonrpc: "2.0",
            id: msg.id,
            result: toolRes
          });
          refreshCases();
        })
        .catch(function (err) {
          sendToView({
            jsonrpc: "2.0",
            id: msg.id,
            error: { code: -32000, message: err.message }
          });
        });
    }
  });

  document.getElementById("search-input").addEventListener("input", renderSidebar);

  fetch("/api/ui-resource")
    .then(function (r) { return r.json(); })
    .then(function (res) {
      frame.srcdoc = res.html;
      return refreshCases();
    })
    .then(function (cases) {
      if (window.location.search.indexOf("demo=1") !== -1) {
        setTimeout(function () { selectCase("L3A_MOCK_001"); }, 300);
        setTimeout(function () { selectCase("L3A_MOCK_007"); }, 900);
        setTimeout(function () { selectCase("L3A_MOCK_021"); }, 1500);
        setTimeout(function () {
          sendToView({
            jsonrpc: "2.0",
            method: "ui/notifications/demo-flag",
            params: { reason_code: "DATA_CONFLICT_AUDIT" }
          });
        }, 2400);
      } else if (cases.length > 0) {
        selectCase(cases[0].case_id);
      }
    });
})();
</script>
</body>
</html>
"""


async def _read_body(receive: Any) -> bytes:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


async def _send_json(send: Any, status: int, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(raw)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": raw})


def build_host_asgi_app(
    root: Path | None = None, *, flags_path: Path | None = None
) -> Any:
    """Build an ASGI web host bridging HTTP + postMessage to the in-process MCP server."""
    mcp_server = build_case_review_server(root, flags_path=flags_path)

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        path = scope.get("path", "/")
        method = scope.get("method", "GET")

        if method == "GET" and path == "/":
            raw = HOST_HTML.encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/html; charset=utf-8"),
                        (b"content-length", str(len(raw)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": raw})
            return

        if method == "GET" and path == "/api/ui-resource":
            async with Client(mcp_server) as client:
                res = await client.read_resource(UI_RESOURCE_URI)
                item = res.contents[0]
                await _send_json(
                    send,
                    200,
                    {"uri": str(item.uri), "mimeType": item.mime_type, "html": item.text},
                )
            return

        if method == "POST" and path == "/api/tools/call":
            body = json.loads((await _read_body(receive)).decode("utf-8") or "{}")
            name = str(body.get("name") or "")
            arguments = dict(body.get("arguments") or {})
            async with Client(mcp_server) as client:
                result = await client.call_tool(name, arguments)
                await _send_json(
                    send,
                    200,
                    {
                        "isError": bool(result.is_error),
                        "content": [
                            {"type": "text", "text": getattr(c, "text", "")}
                            for c in result.content
                        ],
                        "structuredContent": result.structured_content,
                    },
                )
            return

        await _send_json(send, 404, {"error": "not_found"})

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MCP Apps Web Host for case-review")
    parser.add_argument("--root", default=".", help="Repository root")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--flags", default=None, help="Optional path to flags.jsonl")
    args = parser.parse_args()
    flags_path = Path(args.flags).resolve() if args.flags else None
    app = build_host_asgi_app(Path(args.root).resolve(), flags_path=flags_path)
    print(f"MCP Apps case-review host: http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Automated smoke test for AI Office MCP Server:
1. /health returns 200
2. Unauthenticated /mcp returns 401
3. Valid token returns matching member identity via office_status
4. Full round-trip: meeting_create -> message_post -> message_list (read cursor)
   -> task_create / task_update -> memory_write / memory_search -> decision_create
   -> meeting_close -> meeting_export_markdown -> Boss-only meeting_delete
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


def http_req(url: str, method: str = "GET", headers: dict[str, str] | None = None, body: dict | None = None) -> tuple[int, dict | str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        try:
            return err.code, json.loads(raw)
        except Exception:
            return err.code, raw


def mcp_call(base_url: str, token: str, tool: str, arguments: dict | None = None, req_id: int = 1) -> dict:
    code, resp = http_req(
        f"{base_url}/mcp",
        method="POST",
        headers={"Authorization": f"Bearer {token}"},
        body={"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments or {}}},
    )
    assert code == 200, f"Expected 200, got {code}: {resp}"
    assert isinstance(resp, dict)
    result = resp["result"]
    assert not result.get("isError"), f"Tool {tool} returned error: {result}"
    return json.loads(result["content"][0]["text"])


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    port = 18765
    base_url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["OFFICE_MEMBERS"] = "Boss|boss|tok_boss,Antigravity|member|tok_agy,ClaudeCode|member|tok_claude"
        env["OFFICE_DB_PATH"] = str(Path(tmpdir) / "test.sqlite")
        env["OFFICE_AVATAR_DIR"] = str(Path(tmpdir) / "avatars")

        proc = subprocess.Popen(
            [sys.executable, str(root / "office_server.py"), "--host", "127.0.0.1", "--port", str(port)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(30):
                try:
                    code, health = http_req(f"{base_url}/health")
                    if code == 200:
                        break
                except Exception:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Server failed to start")

            print("1. /health OK:", health)

            # 2. Unauthenticated /mcp -> 401
            code, _ = http_req(f"{base_url}/mcp", method="POST", body={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert code == 401, f"Expected 401 for unauth /mcp, got {code}"
            print("2. Unauthenticated /mcp -> 401 OK")

            # 3. Valid token identity check
            st = mcp_call(base_url, "tok_agy", "office_status")
            assert st["you"]["name"] == "Antigravity"
            print("3. Token identity check OK:", st["you"])

            # 4. Full round-trip
            m = mcp_call(base_url, "tok_agy", "meeting_create", {"title": "Smoke Test Meeting", "topic": "Verify all tools"})
            mid = m["id"]
            msg1 = mcp_call(base_url, "tok_agy", "message_post", {"meeting_id": mid, "content": "Hello @ClaudeCode!"})
            msg_list = mcp_call(base_url, "tok_claude", "message_list", {"meeting_id": mid})
            assert len(msg_list["messages"]) >= 2
            claude_cursor = next(r for r in msg_list["read_status"] if r["member"] == "ClaudeCode")
            assert not claude_cursor["unread"]

            task = mcp_call(base_url, "tok_claude", "task_create", {"title": "Write tests", "assignee": "ClaudeCode", "meeting_id": mid})
            mcp_call(base_url, "tok_claude", "task_update", {"task_id": task["id"], "status": "done"})
            mcp_call(base_url, "tok_agy", "memory_write", {"key": "smoke:test", "content": "All systems nominal", "tags": "test"})
            mems = mcp_call(base_url, "tok_claude", "memory_search", {"query": "nominal"})
            assert len(mems) == 1

            mcp_call(base_url, "tok_boss", "decision_create", {"title": "Ship v1", "content": "Approved after smoke test", "meeting_id": mid})
            closed = mcp_call(base_url, "tok_boss", "meeting_close", {"meeting_id": mid, "conclusion": "Smoke test passed"})
            assert closed["status"] == "closed"

            md_res = mcp_call(base_url, "tok_agy", "meeting_export_markdown", {"meeting_id": mid})
            assert "Smoke Test Meeting" in md_res["markdown"]
            print("4. Full MCP round-trip & Markdown export OK")

            # 5. Boss-only delete check
            code, err_resp = http_req(
                f"{base_url}/mcp",
                method="POST",
                headers={"Authorization": "Bearer tok_agy"},
                body={"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "meeting_delete", "arguments": {"meeting_id": mid}}},
            )
            assert code == 200 and err_resp["result"]["isError"] is True
            mcp_call(base_url, "tok_boss", "meeting_delete", {"meeting_id": mid})
            print("5. Boss-only meeting_delete enforcement OK")

            # 6. Web UI served
            code, html = http_req(f"{base_url}/")
            assert code == 200 and "AI 辦公室" in html
            print("6. Web UI served OK")

            print("\n🎉 所有煙霧測試全數通過！")
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    main()

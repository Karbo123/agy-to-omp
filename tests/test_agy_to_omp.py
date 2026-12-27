#!/usr/bin/env python3
"""End-to-end tests for agy-to-omp (no external dependencies, no real AGY data needed)."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "agy_to_omp_mcp.py"


def make_agy_session(agy_dir: Path, cid: str, title: str, workspace_dir: Path, transcript_lines: list[dict],
                     summary_time: str, step_count: int) -> dict:
    brain = agy_dir / "brain" / cid
    logs = brain / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    full_p = logs / "transcript_full.jsonl"
    full_p.write_text(
        "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in transcript_lines),
        encoding="utf-8",
    )
    out_p = brain / ".system_generated" / "steps" / "5" / "output.txt"
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text("hello\nworld\n", encoding="utf-8")
    log_p = brain / ".system_generated" / "tasks" / "task-7.log"
    log_p.parent.mkdir(parents=True, exist_ok=True)
    log_p.write_text("log line\n", encoding="utf-8")
    upload_p = brain / ".user_uploaded" / "media_test.jpg"
    upload_p.parent.mkdir(parents=True, exist_ok=True)
    upload_p.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 16)
    return {"brain": brain, "out": out_p, "log": log_p, "upload": upload_p}


def build_fixtures(tmp: Path) -> tuple[Path, Path, Path]:
    agy_dir = tmp / "agy"
    ws_dir = tmp / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    agy_dir.mkdir(parents=True, exist_ok=True)
    cid = "11111111-2222-3333-4444-555555555555"
    cid2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    base_brain = agy_dir / "brain" / cid
    base_out_path = base_brain / ".system_generated" / "steps" / "5" / "output.txt"
    base_log_uri = (base_brain / ".system_generated" / "tasks" / "task-7.log").as_uri()

    steps = [
        {
            "step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
            "created_at": "2026-01-01T00:00:00Z",
            "content": (
                "<USER_REQUEST>Please convert me</USER_REQUEST>"
                "<ADDITIONAL_METADATA>The user has uploaded 1 image(s): internal</ADDITIONAL_METADATA>"
            ),
        },
        {
            "step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:01Z", "model": "gemini-test",
            "thinking": "I should inspect and plan.", "content": "Starting.",
            "input_tokens": 10, "output_tokens": 5, "tool_calls": [
                {"name": "read_file", "args": {"Path": str(base_out_path), "StartLine": 1, "EndLine": 2}},
                {"name": "update_steps", "args": {"steps": [
                    {"title": "Task A", "status": "done"},
                    {"title": "Task B", "status": "in_progress"},
                ]}},
                {"name": "manage_task", "args": {"Action": "list"}},
            ],
        },
        {
            "step_index": 2, "type": "GENERIC", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:02Z",
            "content": "Created At: 2026-01-01T00:00:01Z\nShowing lines 1-2 of 2\n1: hello\n2: world",
        },
        {
            "step_index": 3, "type": "GENERIC", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:03Z", "content": "Created At: x\nUpdated steps.",
        },
        {
            "step_index": 4, "type": "GENERIC", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:04Z", "content": "Created At: x\nNo background tasks running.",
        },
        {
            "step_index": 5, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:05Z", "model": "gemini-test",
            "thinking": "Review cadence fired.", "tool_calls": [
                {"name": "enter_plan_mode", "args": {"reason": "[Plan Review Report] internal cadence report"}},
            ],
        },
        {
            "step_index": 6, "type": "GENERIC", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:06Z", "content": "Plan mode is on.",
        },
        {
            "step_index": 7, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE",
            "created_at": "2026-01-01T00:00:07Z",
            "content": (
                "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                "<SYSTEM_MESSAGE>\n[plan review] internal AGY plan review instructions\n</SYSTEM_MESSAGE>\n"
            ),
        },
        {
            "step_index": 8, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:08Z", "model": "gemini-test",
            "thinking": "Write the plan.", "tool_calls": [
                {"name": "exit_plan_mode", "args": {"plan": "# My Plan\n\n1. Do X\n"}},
            ],
        },
        {
            "step_index": 9, "type": "GENERIC", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:09Z", "content": "Plan mode is off.",
        },
        {
            "step_index": 10, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE",
            "created_at": "2026-01-01T00:00:10Z",
            "content": (
                "<SYSTEM_MESSAGE>\nPlan mode is off: this turn runs on the execution model.\n"
                "<plan># My Plan\n\n1. Do X</plan>\n</SYSTEM_MESSAGE>"
            ),
        },
        {
            "step_index": 11, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE",
            "created_at": "2026-01-01T00:00:11Z",
            "content": (
                "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-01-01T00:00:11Z "
                f"sender=77777777-8888-9999-aaaa-bbbbbbbbbbbb/task-7 priority=MEDIUM "
                f'content=Task id "77777777-8888-9999-aaaa-bbbbbbbbbbbb/task-7" finished with result:\n'
                "Duration: 2s\nCommand exited with code 0.\n\nCommand output:\nlog line\n\n"
                f"Log: {base_log_uri}\n</SYSTEM_MESSAGE>"
            ),
        },
        {
            "step_index": 12, "type": "CHECKPOINT", "source": "SYSTEM", "status": "DONE",
            "created_at": "2026-01-01T00:00:12Z",
            "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 50,
            "content": (
                "Resuming from a compaction\n\nYou are continuing work on the task described above.\n\n"
                "This summary was generated at 2026-01-01T00:00:12Z\n\n"
                "<summary>\n# Summary\n\nEarlier context.\n</summary>\n\n"
                "# Conversation Logs\nRead transcript_full.jsonl for details.\n"
            ),
        },
        {
            "step_index": 13, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
            "created_at": "2026-01-01T00:00:13Z", "content": "<USER_REQUEST>继续</USER_REQUEST>",
        },
        {
            "step_index": 14, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:14Z", "model": "gemini-test", "content": "Working",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo hi", "toolSummary": "Echo hi"}}],
        },
        {
            "step_index": 15, "type": "GENERIC", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:15Z",
            "content": "Created At: x\nCommand exited with code 0.\n\nCommand output:\nhi\n",
        },
        {
            "step_index": 16, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-01T00:00:16Z", "model": "gemini-test", "content": "Done",
        },
        {
            "step_index": 17, "type": "ERROR_MESSAGE", "source": "SYSTEM", "status": "DONE",
            "created_at": "2026-01-01T00:00:17Z",
            "error": (
                'API error (attempt 1): request failed: Post "https://example.invalid/v1:stream": '
                "transport error (Unavailable, HTTP 503): No capacity available for model gemini-test on the server: "
                "UNAVAILABLE (code 503): No capacity available for model gemini-test on the server"
            ),
        },
    ]
    make_agy_session(agy_dir, cid, "Fake Session", ws_dir, steps, "2026-01-01 00:00:18", len(steps))

    steps2 = [
        {
            "step_index": 100, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
            "created_at": "2026-01-02T00:00:00Z", "content": "<USER_REQUEST>Continue please</USER_REQUEST>",
        },
        {
            "step_index": 101, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
            "created_at": "2026-01-02T00:00:01Z", "model": "gemini-test", "content": "Continued.",
        },
    ]
    make_agy_session(agy_dir, cid2, "Fake Session Continuation", ws_dir, steps2, "2026-01-02 00:00:02", len(steps2))

    db = agy_dir / "conversation_summaries.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id TEXT, title TEXT, preview TEXT, step_count INTEGER, "
        "last_modified_time TEXT, workspace_uris TEXT, parent_conversation_id TEXT)"
    )
    for row in (
        (cid, "Fake Session", "preview", len(steps), "2026-01-01 00:00:18", json.dumps([ws_dir.as_uri()]), ""),
        (cid2, "Fake Session Continuation", "preview", len(steps2), "2026-01-02 00:00:02", json.dumps([ws_dir.as_uri()]), ""),
    ):
        con.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)", row)
    con.commit()
    con.close()
    return agy_dir, ws_dir, db


class MCPClient:
    def __init__(self, env: dict):
        self.proc = subprocess.Popen(
            [sys.executable, str(SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.next_id = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        req_id = self.next_id
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"MCP server closed early; stderr={err[:1000]}")
        resp = json.loads(line)
        assert resp.get("id") == req_id, resp
        return resp

    def notify(self, method: str, params: dict | None = None) -> None:
        assert self.proc.stdin
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=5)
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass


class AgyToOmpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="agy2omp_test_")
        self.tmp = Path(self.tmp_obj.name)
        self.agy_dir, self.ws_dir, self.db = build_fixtures(self.tmp)
        self.omp_agent = self.tmp / "omp_agent"
        self.env = os.environ.copy()
        self.env["AGY_DATA_DIR"] = str(self.agy_dir)
        self.env["PI_CODING_AGENT_DIR"] = str(self.omp_agent)
        self.env["PYTHONIOENCODING"] = "utf-8"

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_mcp_tools_end_to_end(self) -> None:
        client = MCPClient(self.env)
        try:
            init = client.request(
                "initialize",
                {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
            )
            self.assertEqual(init["result"]["serverInfo"]["name"], "agy-to-omp")
            client.notify("notifications/initialized")

            listed = client.request("tools/list")
            names = [t["name"] for t in listed["result"]["tools"]]
            self.assertEqual(names, ["list_agy_sessions", "agy_to_omp"])

            sessions_resp = client.request("tools/call", {"name": "list_agy_sessions", "arguments": {"limit": 10}})
            self.assertFalse(sessions_resp["result"]["isError"])
            payload = json.loads(sessions_resp["result"]["content"][0]["text"])
            self.assertEqual(payload["count"], 2)
            self.assertEqual(payload["sessions"][0]["title"], "Fake Session Continuation")

            conv_resp = client.request(
                "tools/call",
                {
                    "name": "agy_to_omp",
                    "arguments": {
                        "sessions": [
                            "11111111-2222-3333-4444-555555555555",
                            "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                        ],
                        "title": "[Test] Merged",
                    },
                },
            )
            self.assertFalse(conv_resp["result"]["isError"], conv_resp["result"])
            result = json.loads(conv_resp["result"]["content"][0]["text"])
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["validation_errors"], [])
            self.assertEqual(result["title"], "[Test] Merged")
            self.assertEqual(result["source_ids"], [
                "11111111-2222-3333-4444-555555555555",
                "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            ])

            session_path = Path(result["omp_session_path"])
            self.assertTrue(session_path.is_file())
            self.assertEqual(session_path.stem.split("_", 1)[1], result["omp_session_id"])
            raw_lines = session_path.read_text(encoding="utf-8").splitlines()
            title_line = json.loads(raw_lines[0])
            self.assertEqual(title_line["title"], "[Test] Merged")
            hdr = json.loads(raw_lines[1])
            self.assertEqual(hdr["type"], "session")
            self.assertEqual(hdr["id"], result["omp_session_id"])
            entries = [json.loads(l) for l in raw_lines[2:]]

            visible_entries = [e for e in entries if e.get("type") != "custom"]
            visible_blob = json.dumps(visible_entries, ensure_ascii=False)
            for forbidden in ("read_file", "update_steps", "manage_task", "enter_plan_mode", "exit_plan_mode",
                              "plan review", "ADDITIONAL_METADATA", ".system_generated", ".user_uploaded"):
                self.assertNotIn(forbidden, visible_blob)

            hidden = [e for e in entries if e.get("type") == "custom" and e.get("customType") == "antigravity-internal"]
            self.assertGreaterEqual(len(hidden), 5)
            self.assertTrue(any(e["data"].get("kind") == "tool" and e["data"].get("tool") == "manage_task" for e in hidden))
            self.assertTrue(any(e["data"].get("kind") == "system-message" for e in hidden))

            # Native tool names / results.
            tool_calls = []
            tool_results = []
            for e in entries:
                if e.get("type") == "message":
                    m = e["message"]
                    if m.get("role") == "assistant":
                        tool_calls.extend(b for b in m.get("content", []) if b.get("type") == "toolCall")
                    elif m.get("role") == "toolResult":
                        tool_results.append(m)
            self.assertEqual([c["name"] for c in tool_calls], ["read", "todo", "bash"])
            self.assertEqual([r["toolName"] for r in tool_results], ["read", "todo", "bash"])
            self.assertEqual({c["id"] for c in tool_calls}, {r["toolCallId"] for r in tool_results})

            read_call = tool_calls[0]
            self.assertEqual(read_call["arguments"]["path"], "local://antigravity-archive/steps/5/output.txt:1-2")
            read_res = tool_results[0]
            self.assertEqual(read_res["content"][0]["text"], "hello\nworld")
            self.assertEqual(read_res["details"]["displayContent"]["startLine"], 1)
            self.assertEqual(read_res["details"]["meta"]["source"]["value"], "local://antigravity-archive/steps/5/output.txt")

            todo_res = tool_results[1]
            phases = todo_res["details"]["phases"]
            self.assertEqual([t["status"] for t in phases[0]["tasks"]], ["completed", "in_progress"])

            bash_res = tool_results[2]
            self.assertEqual(bash_res["content"][0]["text"], "hi")
            self.assertFalse(bash_res["isError"])

            # Plans -> native mode_change + local plan file.
            mode_changes = [e for e in entries if e.get("type") == "mode_change"]
            self.assertIn("plan", [e.get("mode") for e in mode_changes])
            approved = [e for e in mode_changes if e.get("mode") == "none"]
            self.assertTrue(approved)
            plan_url = approved[-1]["data"]["approvedPlanFilePath"]
            self.assertTrue(plan_url.startswith("local://plan-"))
            plan_file = Path(result["artifact_dir"]) / "local" / plan_url[len("local://"):]
            self.assertEqual(plan_file.read_text(encoding="utf-8"), "# My Plan\n\n1. Do X\n")

            # Checkpoints -> cleaned OMP compaction.
            compactions = [e for e in entries if e.get("type") == "compaction"]
            self.assertEqual(len(compactions), 1)
            comp = compactions[0]
            self.assertIn("# Summary", comp["summary"])
            self.assertNotIn("Resuming from a compaction", comp["summary"])
            self.assertNotIn("Conversation Logs", comp["summary"])
            self.assertEqual(comp["firstKeptEntryId"], comp["id"])

            # System messages -> async-result and sanitized error.
            customs = [e for e in entries if e.get("type") == "custom_message"]
            async_msgs = [e for e in customs if e.get("customType") == "async-result"]
            self.assertEqual(len(async_msgs), 1)
            self.assertIn("Background job task-7 has completed.", async_msgs[0]["content"])
            self.assertIn("local://antigravity-archive/tasks/task-7.log", async_msgs[0]["content"])
            self.assertIn("local://antigravity-archive/tasks/task-7.log", async_msgs[0]["content"])
            note = [e for e in customs if e.get("customType") == "session-migration-note"]
            self.assertTrue(note and "[Test] Merged" not in note[0]["content"])
            err_msgs = [
                e["message"].get("errorMessage")
                for e in entries
                if e.get("type") == "message" and e["message"].get("role") == "assistant"
                and e["message"].get("stopReason") == "error"
            ]
            self.assertIn("API error: model capacity unavailable (HTTP 503)", err_msgs)

            # Archive files copied under local/antigravity-archive.
            local = Path(result["artifact_dir"]) / "local"
            arc = local / "antigravity-archive"
            self.assertTrue((arc / "sources" / "11111111-2222-3333-4444-555555555555" / "transcript_full.jsonl").is_file())
            self.assertTrue((arc / "sources" / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" / "transcript_full.jsonl").is_file())
            self.assertTrue((arc / "steps" / "5" / "output.txt").is_file())
            self.assertTrue((arc / "tasks" / "task-7.log").is_file())
            self.assertTrue((arc / "manifest.json").is_file())

            # User messages from both sessions preserved, in chronological order.
            user_texts = [
                "".join(p.get("text", "") for p in e["message"]["content"] if p.get("type") == "text")
                for e in entries
                if e.get("type") == "message" and e["message"].get("role") == "user"
            ]
            self.assertEqual(user_texts, ["Please convert me", "继续", "Continue please"])
        finally:
            client.close()

    def test_install_and_uninstall_mcp(self) -> None:
        env = self.env.copy()
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "install-mcp", "--scope", "user", "--json"],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        info = json.loads(r.stdout)
        cfg_path = Path(info["config_path"])
        self.assertEqual(cfg_path, self.omp_agent / "mcp.json")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        entry = cfg["mcpServers"]["agy-to-omp"]
        self.assertEqual(entry["type"], "stdio")
        self.assertEqual(entry["command"], sys.executable)
        self.assertEqual(entry["args"], [str(SCRIPT)])
        self.assertGreaterEqual(entry["timeout"], 300000)
        self.assertTrue(entry["enabled"])

        r2 = subprocess.run(
            [sys.executable, str(SCRIPT), "uninstall-mcp", "--scope", "user", "--json"],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["status"], "removed")
        cfg2 = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("agy-to-omp", cfg2["mcpServers"])

    def test_cli_list_and_convert(self) -> None:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "list", "--limit", "5", "--json"],
            capture_output=True, text=True, encoding="utf-8", env=self.env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(r.stdout)["sessions"]
        self.assertEqual(rows[0]["conversation_id"], "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

        r2 = subprocess.run(
            [sys.executable, str(SCRIPT), "convert", "11111111", "--title", "CLI Import", "--json"],
            capture_output=True, text=True, encoding="utf-8", env=self.env,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        res = json.loads(r2.stdout)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["title"], "CLI Import")
        self.assertTrue(Path(res["omp_session_path"]).is_file())


if __name__ == "__main__":
    unittest.main()

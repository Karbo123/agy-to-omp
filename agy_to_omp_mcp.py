#!/usr/bin/env python3
"""agy-to-omp: lossless Antigravity (agy) -> oh-my-pi (omp) v3 session converter + MCP server.

A single-file, zero-dependency Python 3.10+ script that runs as:
  * a stdio MCP server (default when invoked without arguments), exposing:
      - list_agy_sessions : inspect local Antigravity conversations
      - agy_to_omp        : convert one or more AGY conversations into one native OMP session
  * a CLI tool:
      - agy_to_omp_mcp.py list [--limit N] [--query Q] [--json]
      - agy_to_omp_mcp.py convert <id|prefix|title|latest>... [--title T] [--target-cwd DIR] [--json]
      - agy_to_omp_mcp.py install-mcp [--scope user|project] [--project-dir DIR]
      - agy_to_omp_mcp.py uninstall-mcp [--scope user|project] [--project-dir DIR]
      - agy_to_omp_mcp.py mcp

Conversion highlights:
- every AGY tool call/result is translated into the matching OMP tool (read / bash / write /
  edit / todo / task / web_search / ask) with OMP-native arguments, result text and details
  so the transcript renders like a native OMP session;
- AGY-internal mechanics (update_focus, manage_task, define_subagent, run_workflow, schedule,
  enter/exit plan-mode calls, plan-review system instructions) are preserved in hidden
  `custom` entries (on disk only, never sent to the model or shown in the transcript);
- AGY plans become native OMP `mode_change` entries + `local://` plan files, so OMP injects
  the approved plan into the next turn natively;
- AGY compaction checkpoints become OMP `compaction` entries with cleaned summaries;
- AGY system messages become native OMP async-result / background notices;
- AGY internal file links and attachments are copied into the session's
  `local/antigravity-archive/` and rewritten to `local://antigravity-archive/...`;
- multiple AGY conversations (e.g. a base session + its continuation) can be merged
  chronologically into one complete OMP session;
- raw AGY transcripts and logs are archived under `local://antigravity-archive/` (lossless).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html as html_mod
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import traceback
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

HOME = Path.home()
MCP_SCHEMA_URL = "https://raw.githubusercontent.com/can1357/oh-my-pi/main/packages/coding-agent/src/config/mcp-schema.json"
SERVER_NAME = "agy-to-omp"
SERVER_VERSION = "1.0.0"


def agent_dir() -> Path:
    """Resolve the active OMP agent directory at call time (supports env overrides/profiles)."""
    env = os.environ.get("PI_CODING_AGENT_DIR")
    if env:
        return Path(env).expanduser()
    profile = os.environ.get("OMP_PROFILE") or os.environ.get("PI_PROFILE")
    if profile:
        return Path.home() / ".omp" / "profiles" / profile / "agent"
    return Path.home() / ".omp" / "agent"


def omp_sessions_dir() -> Path:
    return agent_dir() / "sessions"


def blobs_dir() -> Path:
    return agent_dir() / "blobs"

TOOL_OUTPUT_HEADER = re.compile(r"^(?:Step Id: \d+\n)?Created At: [^\n]*\n(?:Completed At: [^\n]*\n)?")
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
ERROR_PREFIX = "Encountered error in step execution:"
FAILED_STATUSES = {"ERROR", "INVALID", "CANCELED", "INTERRUPTED"}

AGY_TRUNCATED_RE = re.compile(
    r"The tool's output was truncated[^\n]*?file at (file:///[^\s]+?)(?:\.(?:\n|$)|\.\s)",
    re.IGNORECASE,
)
AGY_TRUNCATED_HEAD = re.compile(
    r"^The tool's output was truncated[^\n]*\n\nHere is a preview with the middle of the output truncated:\n",
    re.DOTALL,
)
AGY_EXIT_RE = re.compile(
    r"^Command exited with code (-?\d+)\.(?:\n\n(?:Command output:\n|No output from the command\.))?",
    re.DOTALL,
)
READ_SHOWING_RE = re.compile(r"^Showing lines (\d+)-(\d+) of (\d+)\s*$")
READ_PARTIAL_RE = re.compile(r"^Partial read \(lines (\d+)-(\d+) of (\d+)\)\.(.*)$")
READ_ROW_RE = re.compile(r"^(\d+): ?(.*)$")
SYSTEM_MSG_PARSE_RE = re.compile(
    r"^\[Message\] timestamp=(\S+) sender=(\S+) priority=(\S+) content=(.*)$", re.DOTALL
)
TASK_FINISHED_RE = re.compile(r'^Task id "[^"]*/task-(\d+)" finished with result:\s*\n?(.*)$', re.DOTALL)
TASK_CANCELED_RE = re.compile(r'^Task id "[^"]*/task-(\d+)" was canceled with result:\s*\n?(.*)$', re.DOTALL)
TASK_RUNNING_RE = re.compile(r"^Background command is still running after (\d+)s:\s*(.*)$", re.DOTALL)
DURATION_LINE_RE = re.compile(r"^Duration: [^\n]*\n?")
SEARCH_PREAMBLE_RE = re.compile(r'^The search for ".*?" returned the following summary:\n', re.DOTALL)

EMPTY_USAGE = {
    "input": 0,
    "output": 0,
    "cacheRead": 0,
    "cacheWrite": 0,
    "totalTokens": 0,
    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
}

INTERNAL_TOOL_NAMES = {
    "update_focus",
    "manage_task",
    "define_subagent",
    "run_workflow",
    "schedule",
    "enter_plan_mode",
    "exit_plan_mode",
}

OMP_TOOL_RENAMES_IN_SUMMARY = [
    (re.compile(r"\bread_file\b"), "read"),
    (re.compile(r"\brun_command\b"), "bash"),
    (re.compile(r"\bwrite_file\b"), "write"),
    (re.compile(r"\bedit_file\b"), "edit"),
    (re.compile(r"\bupdate_steps\b"), "todo"),
    (re.compile(r"\binvoke_subagent\b"), "task"),
    (re.compile(r"\bsearch_web\b"), "web_search"),
    (re.compile(r"\bask_question\b"), "ask"),
]

FORBIDDEN_SUMMARY_PATTERNS = [
    "Resuming from a compaction",
    "# Conversation Logs",
    "# Subagents",
    "# Running Background Tasks",
    "NOTE: The output was truncated",
    "<truncated ",
]

TODO_STATUS_MAP = {
    "done": "completed",
    "completed": "completed",
    "in_progress": "in_progress",
    "cancelled": "abandoned",
    "canceled": "abandoned",
    "abandoned": "abandoned",
    "pending": "pending",
}


def detect_agy_dir() -> Path:
    env = os.environ.get("AGY_DATA_DIR")
    if env:
        return Path(env).expanduser()
    for cand in (HOME / ".gemini" / "antigravity", HOME / ".gemini" / "antigravity-cli"):
        if (cand / "conversation_summaries.db").is_file() or (cand / "brain").is_dir():
            return cand
    return HOME / ".gemini" / "antigravity"


def detect_omp_model() -> Optional[str]:
    """Detect the user's configured OMP default model, if one can be found.

    Order: OMP config.yml modelRoles.default -> OMP_MODEL/OMP_DEFAULT_MODEL env ->
    the latest model_change recorded in this agent dir's existing sessions.
    Returns None when nothing can be detected; the converted session then writes no
    model_change entries and OMP falls back to its own current default model on resume.
    """
    cfg = agent_dir() / "config.yml"
    if cfg.is_file():
        text = cfg.read_text(encoding="utf-8", errors="replace")
        m = re.search(
            r"modelRoles\s*:\s*(?:\n[ \t]+[^\n]*)*?\n[ \t]+default\s*:\s*[\"']?([^\"'\s#]+)",
            text,
        )
        if m:
            spec = m.group(1).strip()
            spec = re.sub(r":(off|minimal|low|medium|high|xhigh|max|auto)$", "", spec)
            if "/" in spec:
                return spec
    for env_name in ("OMP_MODEL", "OMP_DEFAULT_MODEL"):
        val = os.environ.get(env_name)
        if val and "/" in val:
            spec = re.sub(r":(off|minimal|low|medium|high|xhigh|max|auto)$", "", val.strip())
            if "/" in spec:
                return spec
    sessions_dir = omp_sessions_dir()
    if sessions_dir.is_dir():
        try:
            files = sorted(
                sessions_dir.glob("*/*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:20]
        except Exception:
            files = []
        for f in files:
            last_model = None
            try:
                with open(f, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if "model_change" not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if obj.get("type") == "model_change" and obj.get("model"):
                            last_model = str(obj["model"])
                if last_model:
                    return last_model
            except Exception:
                continue
    return None


def decode_file_uri_windows(uri: str) -> str:
    if not uri.startswith("file:"):
        return uri
    parsed = urlparse(uri)
    p = unquote(parsed.path or "")
    if re.match(r"^/[A-Za-z]:", p):
        p = p[1:]
    if os.name == "nt":
        p = p.replace("/", "\\")
    return p


def normalize_cwd(cwd: str) -> str:
    cwd = os.path.expanduser(cwd)
    if os.name == "nt":
        norm = os.path.normpath(cwd)
        # OMP compares session cwds by path.resolve() string equality; keep the drive letter
        # uppercase so a lowercase AGY workspace URI matches existing OMP sessions on Windows.
        if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
            norm = norm[0].upper() + norm[1:]
        return norm
    return os.path.abspath(cwd)


def canonical_cwd(cwd: str) -> str:
    """Prefer the exact cwd string already recorded by an OMP session for this workspace."""
    norm = normalize_cwd(cwd)
    sessions_dir = omp_sessions_dir()
    if sessions_dir.is_dir():
        for entry in sessions_dir.iterdir():
            if not entry.is_dir():
                continue
            for jf in sorted(entry.glob("*.jsonl")):
                try:
                    with open(jf, "r", encoding="utf-8", errors="replace") as f:
                        f.readline()
                        hdr = json.loads(f.readline())
                    if hdr.get("type") == "session" and hdr.get("cwd"):
                        if normalize_cwd(hdr["cwd"]).lower() == norm.lower():
                            return hdr["cwd"]
                except Exception:
                    pass
    return norm


def encode_omp_session_dir_name(cwd: str) -> str:
    norm = normalize_cwd(cwd)
    home_str = normalize_cwd(str(HOME))
    if norm == home_str:
        return "-"
    try:
        rel = os.path.relpath(norm, home_str)
        if not rel.startswith(".."):
            return "-" + re.sub(r"[/\\:]", "-", rel)
    except ValueError:
        pass
    safe = re.sub(r"[/\\:]", "-", norm.lstrip("/\\"))
    return f"--{safe}--"


def resolve_session_dir(target_cwd: str) -> Path:
    norm = normalize_cwd(target_cwd)
    sessions_dir = omp_sessions_dir()
    if sessions_dir.is_dir():
        for entry in sessions_dir.iterdir():
            if not entry.is_dir():
                continue
            for jf in sorted(entry.glob("*.jsonl")):
                try:
                    with open(jf, "r", encoding="utf-8", errors="replace") as f:
                        f.readline()
                        line = f.readline()
                    hdr = json.loads(line)
                    if hdr.get("type") == "session" and hdr.get("cwd"):
                        if normalize_cwd(hdr["cwd"]).lower() == norm.lower():
                            return entry
                except Exception:
                    pass
    return sessions_dir / encode_omp_session_dir_name(norm)


def load_summaries(agy_dir: Path) -> List[dict]:
    db = agy_dir / "conversation_summaries.db"
    rows: List[dict] = []
    if db.is_file():
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            cols = [r[1] for r in con.execute("PRAGMA table_info('conversation_summaries')")]
            sel = [
                c
                for c in (
                    "conversation_id",
                    "title",
                    "preview",
                    "step_count",
                    "last_modified_time",
                    "workspace_uris",
                    "parent_conversation_id",
                )
                if c in cols
            ]
            for row in con.execute(f"SELECT {','.join(sel)} FROM conversation_summaries"):
                rows.append(dict(zip(sel, row)))
        finally:
            con.close()
    return rows


def resolve_session(agy_dir: Path, selector: str) -> dict:
    summaries = load_summaries(agy_dir)
    selector = selector.strip()
    picked = None
    if selector == "latest":
        rows = [r for r in summaries if not (r.get("parent_conversation_id") or "")]
        rows.sort(key=lambda r: str(r.get("last_modified_time") or ""), reverse=True)
        picked = rows[0] if rows else None
    else:
        exact = [r for r in summaries if r.get("conversation_id") == selector]
        if exact:
            picked = exact[0]
        else:
            pref = [
                r
                for r in summaries
                if str(r.get("conversation_id", "")).lower().startswith(selector.lower())
            ]
            if pref:
                picked = sorted(pref, key=lambda r: str(r.get("last_modified_time") or ""), reverse=True)[0]
            else:
                sub = [
                    r
                    for r in summaries
                    if selector.lower() in f"{r.get('title','')} {r.get('preview','')}".lower()
                ]
                if sub:
                    sub.sort(key=lambda r: str(r.get("last_modified_time") or ""), reverse=True)
                    picked = sub[0]
    if not picked:
        if (agy_dir / "brain" / selector).is_dir():
            picked = {"conversation_id": selector, "title": "", "preview": "", "workspace_uris": ""}
        else:
            raise ValueError(f"AGY session not found: {selector!r} under {agy_dir}")
    cid = picked["conversation_id"]
    brain = agy_dir / "brain" / cid
    full_p = brain / ".system_generated" / "logs" / "transcript_full.jsonl"
    compact_p = brain / ".system_generated" / "logs" / "transcript.jsonl"
    transcript = full_p if full_p.is_file() else compact_p
    if not transcript or not transcript.is_file():
        raise ValueError(f"No transcript for AGY session {cid} (checked {full_p})")
    workspace = ""
    try:
        uris = json.loads(picked.get("workspace_uris") or "[]")
        if uris:
            workspace = decode_file_uri_windows(uris[0])
    except Exception:
        pass
    return {
        "id": cid,
        "title": picked.get("title") or "",
        "preview": picked.get("preview") or "",
        "workspace": workspace,
        "transcript": transcript,
        "compact": transcript == compact_p,
        "brain": brain,
    }


def iso_to_ms(iso: Optional[str], fallback: int) -> int:
    if not iso:
        return fallback
    try:
        s = iso.replace("Z", "+00:00")
        return int(dt.datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        return fallback


def parse_steps(path: Path, compact: bool) -> List[dict]:
    steps: List[dict] = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                step = json.loads(line)
            except Exception:
                continue
            if not isinstance(step, dict):
                continue
            if compact and isinstance(step.get("tool_calls"), list):
                for tc in step["tool_calls"]:
                    args = tc.get("args") if isinstance(tc, dict) else None
                    if isinstance(args, dict):
                        for k, v in list(args.items()):
                            if isinstance(v, str):
                                try:
                                    args[k] = json.loads(v)
                                except Exception:
                                    pass
            steps.append(step)
    return steps


def make_title_line(title: str, updated_at: str) -> str:
    base = {"type": "title", "v": 1, "title": title, "source": "user", "updatedAt": updated_at, "pad": ""}
    while True:
        raw = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) <= 254 or len(base["title"]) <= 1:
            break
        base["title"] = base["title"][:-1]
    pad_len = max(0, 255 - len(raw))
    base["pad"] = " " * pad_len
    line = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    while len(line) > 255:
        base["pad"] = base["pad"][:-1]
        line = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return line.decode("utf-8")


def detect_image_mime(data: bytes) -> Optional[str]:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    return None


class BlobStore:
    def __init__(self, blobs_dir: Path):
        self.dir = blobs_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.copied = 0
        self.existing = 0
        self.cache: Dict[str, Optional[Tuple[str, str]]] = {}

    def add_image(self, path: str) -> Optional[dict]:
        if path in self.cache:
            hit = self.cache[path]
            if hit is None:
                return None
            h, mt = hit
            return {"type": "image", "data": f"blob:sha256:{h}", "mimeType": mt}
        try:
            p = Path(path)
            if not p.is_file():
                self.cache[path] = None
                return None
            data = p.read_bytes()
            mt = detect_image_mime(data)
            if not mt:
                self.cache[path] = None
                return None
            h = hashlib.sha256(data).hexdigest()
            dest = self.dir / h
            if dest.is_file():
                self.existing += 1
            else:
                tmp = self.dir / f".{h}.{secrets.token_hex(4)}.tmp"
                tmp.write_bytes(data)
                os.replace(tmp, dest)
                self.copied += 1
            self.cache[path] = (h, mt)
            return {"type": "image", "data": f"blob:sha256:{h}", "mimeType": mt}
        except Exception:
            self.cache[path] = None
            return None


def format_todo_summary(phases: List[dict]) -> str:
    """Python port of OMP's formatTodoSummary (tools/todo.ts v19.6.1)."""
    tasks = [t for ph in phases for t in ph["tasks"]]
    if not tasks:
        return "Todo list cleared."
    remaining_by_phase = []
    for ph in phases:
        rem = [t for t in ph["tasks"] if t["status"] in ("pending", "in_progress")]
        if rem:
            remaining_by_phase.append((ph["name"], rem))
    remaining_tasks = [(ph_name, t) for ph_name, rem in remaining_by_phase for t in rem]
    current_idx = next(
        (i for i, ph in enumerate(phases) if any(t["status"] == "in_progress" for t in ph["tasks"])),
        -1,
    )
    if current_idx == -1:
        current_idx = next(
            (i for i, ph in enumerate(phases) if any(t["status"] == "pending" for t in ph["tasks"])),
            -1,
        )
    if current_idx == -1:
        current_idx = len(phases) - 1
    current = phases[current_idx]
    done = sum(1 for t in current["tasks"] if t["status"] in ("completed", "abandoned"))
    lines: List[str] = []
    if not remaining_tasks:
        lines.append("Remaining items: none.")
    else:
        lines.append(f"Remaining items ({len(remaining_tasks)}):")
        for ph_name, t in remaining_tasks:
            lines.append(f"  - {t['content']} [{t['status']}] ({ph_name})")
    closed_all = sum(1 for t in tasks if t["status"] in ("completed", "abandoned"))
    worked_ahead = any(
        any(t["status"] in ("completed", "abandoned") for t in ph["tasks"])
        for idx, ph in enumerate(phases)
        if idx > current_idx
    )
    lines.append(f"Overall: {closed_all}/{len(tasks)} done, {len(remaining_tasks)} open.")
    suffix = (
        " — the in-progress pointer auto-advances to the earliest open task on each completion, "
        "so it can sit behind out-of-order work (nothing was un-completed)."
        if worked_ahead
        else "."
    )
    lines.append(f'Active phase {current_idx + 1}/{len(phases)} "{current["name"]}" ({done}/{len(current["tasks"])}){suffix}')
    for ph in phases:
        lines.append(f"  {ph['name']}:")
        for t in ph["tasks"]:
            checkbox = "[X]" if t["status"] == "completed" else "[ ]"
            tag = (
                " (in progress)"
                if t["status"] == "in_progress"
                else " (dropped)"
                if t["status"] == "abandoned"
                else ""
            )
            lines.append(f"    - {checkbox} {t['content']}{tag}")
    return "\n".join(lines)


def clean_error_text(text: str) -> str:
    text = text.strip()
    while text.startswith(ERROR_PREFIX):
        text = text[len(ERROR_PREFIX) :].strip()
    return text


def sanitize_agy_error(msg: Optional[str]) -> str:
    s = (msg or "Antigravity request failed").strip()
    s = re.sub(r'\s*Post "https?://[^"]+"\s*:?\s*', " ", s)
    s = re.sub(r"^API error \(attempt \d+\):\s*", "API error: ", s)
    s = re.sub(r"^API error:\s*request failed:\s*", "API error: ", s)
    s = re.sub(r"^API error:\s*failed to get load code assist response:\s*", "API error: ", s)
    s = re.sub(
        r"^API error: (?:transport error \(Unavailable, HTTP 503\): )?No capacity available for model .*$",
        "API error: model capacity unavailable (HTTP 503)",
        s,
    )
    s = re.sub(r"^API error: .*?UNAVAILABLE \(code 503\): No capacity available for model .*$", "API error: model capacity unavailable (HTTP 503)", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def camel_name(source: str, used: set) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", source or "")
    base = "".join(p[:1].upper() + p[1:] for p in parts if p) or "Subagent"
    if not base[0].isalpha():
        base = "Agent" + base
    base = base[:32]
    name = base
    i = 2
    while name in used:
        suffix = str(i)
        name = base[: 32 - len(suffix)] + suffix
        i += 1
    used.add(name)
    return name


def plan_slug(plan_text: str, ordinal: int) -> str:
    first = next((ln.strip() for ln in plan_text.splitlines() if ln.strip()), "")
    if first.startswith("#"):
        first = first.lstrip("#").strip()
    first = re.sub(r"[`*_\[\](){}]", " ", first)
    words = re.findall(r"[A-Za-z0-9]+", first)[:8]
    slug = "-".join(w.lower() for w in words)[:44].strip("-")
    if not slug:
        return f"plan-{ordinal:02d}.md"
    return f"plan-{ordinal:02d}-{slug}.md"


def extract_system_payload(content: str) -> str:
    idx = content.rfind("<SYSTEM_MESSAGE>")
    if idx != -1:
        payload = content[idx + len("<SYSTEM_MESSAGE>") :].lstrip("\n")
        close = payload.rfind("</SYSTEM_MESSAGE>")
        if close != -1:
            payload = payload[:close]
        return payload.strip()
    return content.strip()


def clean_checkpoint_summary(content: str) -> str:
    text = content or ""
    # Drop AGY's compaction preamble (through the generated-at line).
    m = re.search(r"^This summary was generated at [^\n]*\n", text, re.MULTILINE)
    if m:
        text = text[m.end() :]
    else:
        first_nl = text.find("\n")
        text = text[first_nl + 1 :] if first_nl != -1 else text
    # If the summary is wrapped in <summary> ... </summary>, keep only its body.
    start = text.find("<summary>")
    if start != -1:
        body = text[start + len("<summary>") :]
        end = body.find("</summary>")
        if end != -1:
            body = body[:end]
        text = body
    else:
        # Drop trailing AGY sections even without a wrapper.
        cut = len(text)
        for marker in ("\n# Conversation Logs", "\n# Subagents", "\n# Running Background Tasks"):
            pos = text.find(marker)
            if pos != -1:
                cut = min(cut, pos)
        text = text[:cut]
    # Clean AGY truncation markers and the trailing AGY reader hint.
    text = re.sub(
        r"\n?<truncated (\d+) bytes>\n\nNOTE: The output was truncated because it was too long\. "
        r"Use a more targeted query or a smaller range to get the information you need\.\s*$",
        "\n\n[Source compaction summary truncated at this point; the full earlier transcript is "
        "preserved in the import archive.]",
        text,
        flags=re.DOTALL,
    )
    text = re.sub(r"<truncated (\d+) bytes>", r"[truncated \1 bytes]", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def convert_sessions(
    sessions: Any,
    title: Optional[str] = None,
    target_cwd: Optional[str] = None,
    agy_dir_arg: Optional[str] = None,
) -> dict:
    """Convert one or more AGY conversations (chronological order) into a native OMP session.

    Returns a JSON-serializable result dict (same shape as the CLI/MCP output).
    Raises ValueError for invalid selectors or missing AGY transcripts.
    """
    if isinstance(sessions, str):
        selectors_in = [sessions]
    elif isinstance(sessions, list):
        selectors_in = [str(x) for x in sessions if isinstance(x, (str, int))]
    else:
        raise ValueError("`sessions` must be a session selector string or a list of selectors")
    selectors_in = [s.strip() for s in selectors_in if s.strip()]
    if not selectors_in:
        raise ValueError("At least one AGY session selector is required")

    agy_dir = Path(agy_dir_arg).expanduser() if agy_dir_arg else detect_agy_dir()
    sources = []
    seen_ids = set()
    for selector in selectors_in:
        resolved = resolve_session(agy_dir, selector)
        if resolved["id"] in seen_ids:
            continue
        seen_ids.add(resolved["id"])
        sources.append(resolved)
    if not sources:
        raise ValueError("No AGY sessions resolved")
    src = sources[0]
    cid = src["id"]
    cids = [s["id"] for s in sources]
    workspace = next((s["workspace"] for s in sources if s["workspace"]), "")
    target_cwd = canonical_cwd(target_cwd or workspace or os.getcwd())
    model = detect_omp_model()
    steps = []
    for s in sources:
        steps.extend(parse_steps(s["transcript"], s["compact"]))

    now = dt.datetime.now(dt.timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    now_ms = int(now.timestamp() * 1000)
    session_id = str(uuid.uuid4())
    file_ts = now_iso.replace(":", "-").replace(".", "-")
    out_dir = resolve_session_dir(target_cwd)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{file_ts}_{session_id}.jsonl"
    artifact_dir = out_dir / f"{file_ts}_{session_id}"
    local_dir = artifact_dir / "local"
    archive_dir = local_dir / "antigravity-archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    local_dir.mkdir(parents=True, exist_ok=True)

    title = title or (src["title"] or f"Antigravity {cid[:8]}")
    blobs = BlobStore(blobs_dir())

    stats: Dict[str, Any] = {
        "steps": len(steps),
        "user": 0,
        "assistant": 0,
        "assistant_error": 0,
        "tool_results": 0,
        "tool_calls": 0,
        "todo_updates": 0,
        "task_spawns": 0,
        "checkpoints": 0,
        "mode_changes": 0,
        "plans": 0,
        "internal_hidden_calls": 0,
        "internal_hidden_system": 0,
        "system_async_results": 0,
        "system_background_notices": 0,
        "error_messages": 0,
        "unknown_steps": 0,
        "media_images": 0,
        "media_archived": 0,
        "media_missing": 0,
        "archive_files_copied": 0,
    }
    plan_files: List[dict] = []
    warnings: List[str] = []

    used_ids: set = set()
    lines: List[str] = []
    parent_id: Optional[str] = None

    def new_id() -> str:
        while True:
            eid = secrets.token_hex(4)
            if eid not in used_ids:
                used_ids.add(eid)
                return eid

    def add_entry(entry: dict, eid: Optional[str] = None) -> str:
        nonlocal parent_id
        if eid is None:
            eid = new_id()
        else:
            while eid in used_ids:
                eid = new_id()
            used_ids.add(eid)
        entry["id"] = eid
        entry["parentId"] = parent_id
        lines.append(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        parent_id = eid
        return eid

    # ---------------- archive: internal file refs & media ---------------- #
    brain_roots: Dict[str, Path] = {s["id"]: s["brain"] for s in sources}
    brain_root_path = agy_dir / "brain"
    brain_root_norm = str(brain_root_path).replace("\\", "/")
    brain_root_pat = re.escape(brain_root_norm).replace("/", r"[\\/]")
    step_ref_re = re.compile(
        r"(?:file:///)?" + brain_root_pat + r"[\\/]([0-9A-Fa-f-]{8,})[\\/]\.system_generated[\\/](steps|tasks)[\\/]([^\s\"'<>),;`\]|*]+)",
        re.IGNORECASE,
    )
    attach_ref_re = re.compile(
        r"(?:file:///)?" + brain_root_pat + r"[\\/]([0-9A-Fa-f-]{8,})[\\/](\.user_uploaded|\.tempmediaStorage)[\\/]([^\s\"'<>),;`\]|*]+)",
        re.IGNORECASE,
    )
    copied_refs: Dict[Tuple[str, str, str], str] = {}
    copied_attach: Dict[Tuple[str, str, str], str] = {}
    ref_dest_owner: Dict[Tuple[str, str], str] = {}
    attach_dest_owner: Dict[str, str] = {}

    def trim_rel(rel: str) -> str:
        return rel.replace("\\", "/").strip().rstrip(".,;:'\"`)]")

    def copy_step_or_task_ref(source_cid: str, kind: str, rel: str) -> Optional[str]:
        rel = trim_rel(rel)
        key = (source_cid, kind, rel)
        if key in copied_refs:
            return copied_refs[key]
        source_brain = brain_roots.get(source_cid) or (brain_root_path / source_cid)
        fp = source_brain / ".system_generated" / kind / rel.replace("/", os.sep)
        if not fp.is_file():
            return None
        dest_rel = rel
        owner = ref_dest_owner.get((kind, dest_rel))
        if owner and owner != source_cid:
            dest_rel = f"{source_cid[:8]}/{rel}"
            owner = ref_dest_owner.get((kind, dest_rel))
            if owner and owner != source_cid:
                dest_rel = f"{source_cid}/{rel}"
        dest = archive_dir / kind / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.is_file() or dest.stat().st_size != fp.stat().st_size:
            shutil.copy2(fp, dest)
            stats["archive_files_copied"] += 1
        url = f"local://antigravity-archive/{kind}/{dest_rel}"
        copied_refs[key] = url
        ref_dest_owner[(kind, dest_rel)] = source_cid
        return url

    def copy_attach_ref(source_cid: str, folder: str, name: str) -> Optional[str]:
        name = trim_rel(name)
        key = (source_cid, folder, name)
        if key in copied_attach:
            return copied_attach[key]
        source_brain = brain_roots.get(source_cid) or (brain_root_path / source_cid)
        fp = source_brain / folder / name
        if not fp.is_file():
            return None
        dest_name = name
        owner = attach_dest_owner.get(dest_name)
        if owner and owner != source_cid:
            dest_name = f"{source_cid[:8]}_{name}"
        dest = archive_dir / "media" / dest_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.is_file() or dest.stat().st_size != fp.stat().st_size:
            shutil.copy2(fp, dest)
            stats["archive_files_copied"] += 1
        url = f"local://antigravity-archive/media/{dest_name}"
        copied_attach[key] = url
        attach_dest_owner[dest_name] = source_cid
        return url

    def rewrite_refs(text: Optional[str]) -> Optional[str]:
        if not text:
            return text

        def repl_step(m: re.Match) -> str:
            url = copy_step_or_task_ref(m.group(1), m.group(2), m.group(3))
            if url:
                return url
            return f"local://antigravity-archive/{m.group(2)}/{trim_rel(m.group(3))}"

        def repl_attach(m: re.Match) -> str:
            url = copy_attach_ref(m.group(1), m.group(2), m.group(3))
            if url:
                return url
            return f"attachment:{trim_rel(m.group(3))}"

        return attach_ref_re.sub(repl_attach, step_ref_re.sub(repl_step, text))

    # Eagerly copy every steps/tasks file and explicit user upload referenced by the raw transcripts.
    # (.tempmediaStorage files are handled on demand from step.media; avoid duplicating them wholesale.)
    try:
        for source in sources:
            raw_text = source["transcript"].read_text(encoding="utf-8", errors="replace")
            for m in step_ref_re.finditer(raw_text):
                copy_step_or_task_ref(m.group(1), m.group(2), m.group(3))
            for m in attach_ref_re.finditer(raw_text):
                if m.group(2) == ".user_uploaded":
                    copy_attach_ref(m.group(1), m.group(2), m.group(3))
    except Exception as exc:
        warnings.append(f"eager archive scan failed: {exc}")

    media_cache: Dict[str, str] = {}

    def archive_media_file(step_index: Any, path_str: str) -> Optional[str]:
        """Copy a non-image media file into local/antigravity-archive/media and return local:// URL."""
        if path_str in media_cache:
            return media_cache[path_str]
        p = Path(path_str)
        if not p.is_file():
            stats["media_missing"] += 1
            return None
        name = p.name
        dest = archive_dir / "media" / name
        if dest.exists() and dest.stat().st_size != p.stat().st_size:
            name = f"{p.stem}_{hashlib.sha256(path_str.encode('utf-8')).hexdigest()[:8]}{p.suffix}"
            dest = archive_dir / "media" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.is_file():
            shutil.copy2(p, dest)
            stats["archive_files_copied"] += 1
        url = f"local://antigravity-archive/media/{name}"
        media_cache[path_str] = url
        stats["media_archived"] += 1
        return url

    def media_parts(media: Any, allow_images: bool, step_index: Any = None) -> Tuple[List[dict], List[dict]]:
        """Return (text_notes, image_blocks) for a step's media list."""
        notes: List[dict] = []
        images: List[dict] = []
        if not isinstance(media, list):
            return notes, images
        for item in media:
            if not isinstance(item, dict):
                continue
            uri = item.get("uri") or ""
            mime = item.get("mime_type") or "application/octet-stream"
            path_str = decode_file_uri_windows(uri) if uri.startswith("file:") else uri
            if not path_str:
                stats["media_missing"] += 1
                notes.append({"type": "text", "text": f"[Attachment unavailable: {mime}]"})
                continue
            p = Path(path_str)
            if not p.is_file():
                stats["media_missing"] += 1
                notes.append({"type": "text", "text": f"[Attachment unavailable: {mime}]"})
                continue
            head = b""
            try:
                with open(p, "rb") as fh:
                    head = fh.read(16)
            except Exception:
                head = b""
            if allow_images and (mime.startswith("image/") or detect_image_mime(head)):
                blk = blobs.add_image(path_str)
                if blk is not None:
                    stats["media_images"] += 1
                    images.append(blk)
                    continue
            url = archive_media_file(step_index, path_str)
            if url:
                notes.append({"type": "text", "text": f"[Attachment: {mime}; {url}]"})
            else:
                notes.append({"type": "text", "text": f"[Attachment unavailable: {mime}]"})
        return notes, images

    def step_usage(step: dict) -> dict:
        inp = int(step.get("input_tokens") or 0)
        out = int(step.get("output_tokens") or 0)
        cr = int(step.get("cache_read_tokens") or 0)
        if inp + out + cr == 0:
            return dict(EMPTY_USAGE)
        return {
            "input": inp,
            "output": out,
            "cacheRead": cr,
            "cacheWrite": 0,
            "totalTokens": inp + out + cr,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
        }

    def sanitize_summary(text: str) -> str:
        text = rewrite_refs(text) or ""
        for pat, repl in OMP_TOOL_RENAMES_IN_SUMMARY:
            text = pat.sub(repl, text)
        return text

    # ---------------- header ---------------- #
    lines.append(make_title_line(title, now_iso))
    lines.append(
        json.dumps(
            {
                "type": "session",
                "version": 3,
                "id": session_id,
                "timestamp": now_iso,
                "cwd": target_cwd,
                "title": title,
                "titleSource": "user",
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    if model:
        add_entry(
            {
                "type": "model_change",
                "timestamp": now_iso,
                "model": model,
                "resolvedModelIsFallback": False,
            }
        )
    add_entry(
        {
            "type": "thinking_level_change",
            "timestamp": now_iso,
            "thinkingLevel": "max",
            "configured": None,
        }
    )
    add_entry(
        {
            "type": "custom",
            "customType": "antigravity-lossless-import",
            "timestamp": now_iso,
            "data": {
                "source": "agy",
                "sourceSessionId": cids[0],
                "sourceSessionIds": cids,
                "sourceTitle": src["title"],
                "sourceTitles": [s["title"] for s in sources],
                "sourceCwd": workspace,
                "sourceTranscript": str(src["transcript"]),
                "sourceTranscripts": [
                    {"id": s["id"], "title": s["title"], "transcript": str(s["transcript"])}
                    for s in sources
                ],
                "mode": "lossless-native-v2",
                "importedAt": now_iso,
                "archive": "local://antigravity-archive/",
            },
        }
    )

    def add_hidden(kind: str, data: dict, ts_iso: str) -> None:
        add_entry(
            {
                "type": "custom",
                "customType": "antigravity-internal",
                "timestamp": ts_iso,
                "data": {"kind": kind, **data},
            }
        )

    def add_custom_message(custom_type: str, text: str, ts_iso: str, details: Any = None, display: bool = True) -> None:
        entry: Dict[str, Any] = {
            "type": "custom_message",
            "customType": custom_type,
            "content": rewrite_refs(text) or "",
            "display": display,
            "attribution": "agent",
            "timestamp": ts_iso,
        }
        if details is not None:
            entry["details"] = details
        add_entry(entry)

    # ---------------- plan / tool planning helpers ---------------- #
    pending: List[dict] = []
    conv_names: Dict[str, str] = {}
    seen_agent_messages: set = set()
    used_agent_names: set = set()
    used_plan_names: set = set()
    plan_seq = 0

    def read_target(file: str, start: Optional[int], end: Optional[int]) -> str:
        if end is not None:
            return f"{file}:{start or 1}-{end}"
        return file if start is None or start == 1 else f"{file}:{start}-"

    def build_edit_input(path: str, call_args: dict) -> Optional[str]:
        pairs: List[Tuple[str, str]] = []
        if isinstance(call_args.get("Target"), str) and isinstance(call_args.get("Replacement"), str):
            pairs.append((call_args["Target"], call_args["Replacement"]))
        edits = call_args.get("Edits")
        if isinstance(edits, list):
            for e in edits:
                if isinstance(e, dict) and isinstance(e.get("Target"), str) and isinstance(e.get("Replacement"), str):
                    pairs.append((e["Target"], e["Replacement"]))
        if not pairs:
            return None
        out = [f"@@:open {path}"]
        for old, new in pairs:
            out.extend(["@@:find", old, "@@:rep", new])
        return "\n".join(out)

    def build_ask_html(questions: List[dict]) -> str:
        parts = ["<form>"]
        for idx, q in enumerate(questions, 1):
            qt = str(q.get("question") or f"Question {idx}")
            parts.append(f"<p>{html_mod.escape(qt)}</p>")
            options = q.get("options") or []
            name = f"q{idx}"
            if isinstance(options, list) and options:
                typ = "checkbox" if q.get("is_multi_select") else "radio"
                parts.append("<fieldset>")
                parts.append(f"<legend>Q{idx}</legend>")
                for opt in options:
                    opt_s = str(opt)
                    parts.append(
                        f'<label><input type="{typ}" name="{name}" value="{html_mod.escape(opt_s, True)}"> '
                        f"{html_mod.escape(opt_s)}</label>"
                    )
                parts.append("</fieldset>")
            else:
                parts.append(f'<label>Q{idx} <input type="text" name="{name}"></label>')
        parts.append("</form>")
        return "\n".join(parts)

    def build_plan_for_call(name: str, call_args: dict, pos: int, ordinal: int, step_index: Any) -> dict:
        nonlocal plan_seq
        plan: Dict[str, Any] = {
            "agy_name": name,
            "args": call_args,
            "call_step_index": step_index,
            "pos": pos,
            "ordinal": ordinal,
        }

        def visible(omp_name: str, omp_args: dict, intent: Optional[str], kind: str = "visible") -> dict:
            call_id = f"agy-{pos}-{ordinal}"
            plan.update(
                {
                    "kind": kind,
                    "omp_name": omp_name,
                    "omp_args": omp_args,
                    "intent": intent,
                    "call_id": call_id,
                }
            )
            if intent:
                omp_args.setdefault("i", intent)
            return plan

        if name == "read_file":
            file = call_args.get("Path")
            if isinstance(file, str) and file:
                start = call_args.get("StartLine")
                end = call_args.get("EndLine")
                start = int(start) if isinstance(start, int) and start > 0 else None
                end = int(end) if isinstance(end, int) and end > 0 else None
                orig_name = Path(file.replace("\\", "/")).name
                file_clean = rewrite_refs(file) or file
                intent = f"Reading {orig_name}"
                return visible("read", {"path": read_target(file_clean, start, end)}, intent)
            return plan | {"kind": "hidden"}

        if name == "run_command":
            cmd = call_args.get("CommandLine")
            if isinstance(cmd, str) and cmd:
                summary = call_args.get("toolSummary")
                intent = summary if isinstance(summary, str) and summary.strip() else "Running command"
                cmd_clean = rewrite_refs(cmd) or cmd
                return visible("bash", {"command": cmd_clean}, intent)
            return plan | {"kind": "hidden"}

        if name == "write_file":
            file = call_args.get("Path")
            content = call_args.get("Content")
            if isinstance(file, str) and file and isinstance(content, str):
                intent = f"Writing {Path(file).name}"
                return visible("write", {"path": file, "content": content}, intent)
            return plan | {"kind": "hidden"}

        if name == "edit_file":
            file = call_args.get("Path")
            if isinstance(file, str) and file:
                input_text = build_edit_input(file, call_args)
                if input_text is not None:
                    intent = f"Editing {Path(file).name}"
                    return visible("edit", {"input": input_text}, intent)
            return plan | {"kind": "hidden"}

        if name == "search_web":
            query = call_args.get("query")
            if isinstance(query, str) and query:
                q = query
                domain = call_args.get("domain")
                if isinstance(domain, str) and domain:
                    q = f"{q} site:{domain}"
                intent = f"Searching the web for {query[:60]}"
                return visible("web_search", {"query": q}, intent)
            return plan | {"kind": "hidden"}

        if name == "update_steps":
            raw_steps = call_args.get("steps")
            items: List[dict] = []
            if isinstance(raw_steps, list):
                for item in raw_steps:
                    if not isinstance(item, dict):
                        continue
                    title_s = item.get("title")
                    if not isinstance(title_s, str) or not title_s.strip():
                        continue
                    status_s = item.get("status")
                    status_s = TODO_STATUS_MAP.get(str(status_s), "pending")
                    items.append({"content": title_s, "status": status_s})
            if not items:
                return plan | {"kind": "hidden"}
            phases = [{"name": "Tasks", "tasks": items}]
            plan.update(
                {
                    "kind": "todo",
                    "phases": phases,
                    "call_id": f"agy-{pos}-{ordinal}",
                    "omp_name": "todo",
                    "omp_args": {
                        "i": "Updating todo list",
                        "op": "init",
                        "list": [{"phase": "Tasks", "items": [it["content"] for it in items]}],
                    },
                    "intent": "Updating todo list",
                }
            )
            return plan

        if name == "ask_question":
            questions = call_args.get("questions")
            if isinstance(questions, list) and questions and all(isinstance(q, dict) for q in questions):
                plan.update(
                    {
                        "kind": "ask",
                        "questions": questions,
                        "call_id": f"agy-{pos}-{ordinal}",
                        "omp_name": "ask",
                        "omp_args": {"i": "Asking user", "html": build_ask_html(questions)},
                        "intent": "Asking user",
                    }
                )
                return plan
            return plan | {"kind": "hidden"}

        if name == "invoke_subagent":
            prompt = call_args.get("Prompt")
            if isinstance(prompt, str) and prompt:
                type_name = call_args.get("TypeName") or call_args.get("Role") or "subagent"
                agent_name = camel_name(str(type_name), used_agent_names)
                role = call_args.get("Role") if isinstance(call_args.get("Role"), str) else None
                intent = role or f"Spawning subagent {agent_name}"
                task_args = {
                    "i": intent,
                    "context": "Task delegated from the imported Antigravity session.",
                    "name": agent_name,
                    "solutionSpace": role or "one independent report",
                    "tasks": [{"name": agent_name, "task": prompt}],
                }
                plan.update(
                    {
                        "kind": "task",
                        "agent_name": agent_name,
                        "call_id": f"agy-{pos}-{ordinal}",
                        "omp_name": "task",
                        "omp_args": task_args,
                        "intent": intent,
                    }
                )
                return plan
            return plan | {"kind": "hidden"}

        if name == "enter_plan_mode":
            plan["kind"] = "plan_enter"
            return plan
        if name == "exit_plan_mode":
            plan["kind"] = "plan_exit"
            return plan
        if name in INTERNAL_TOOL_NAMES:
            plan["kind"] = "hidden"
            return plan

        # Unknown AGY tool: keep it as a foreign-name call (like OMP's native importer).
        plan.update(
            {
                "kind": "foreign",
                "omp_name": name,
                "omp_args": dict(call_args),
                "intent": None,
                "call_id": f"agy-{pos}-{ordinal}",
            }
        )
        return plan

    def write_plan_file(plan_text: str) -> str:
        nonlocal plan_seq
        plan_seq += 1
        base = plan_slug(plan_text, plan_seq)
        stem, ext = os.path.splitext(base)
        name = base
        i = 2
        while name in used_plan_names:
            name = f"{stem}-{i}{ext}"
            i += 1
        used_plan_names.add(name)
        fp = local_dir / name
        fp.parent.mkdir(parents=True, exist_ok=True)
        content = plan_text if plan_text.endswith("\n") else plan_text + "\n"
        fp.write_text(content, encoding="utf-8", newline="\n")
        plan_files.append({"file": name, "url": f"local://{name}", "bytes": len(content.encode("utf-8"))})
        return name

    def output_to_prefix(text: str, local_url: Optional[str], include_note: bool = True) -> str:
        """Rewrite an AGY truncated-output preview into a clean OMP-style block."""
        m = AGY_TRUNCATED_HEAD.match(text)
        if not m:
            return text
        rest = text[m.end() :]
        rest = DURATION_LINE_RE.sub("", rest, count=1)
        if local_url and include_note:
            note = f"[Output truncated in the middle; full output: {local_url}]"
            return f"{note}\n\n{rest}"
        return f"[Output truncated in the middle]\n\n{rest}"

    def translate_bash_result(body: str, status: str, error: Optional[str], failed: bool) -> dict:
        """Return {content, details, isError, background_raw?} for a run_command result."""
        if status == "RUNNING" and body.lstrip().startswith("Tool is running as a background task"):
            m = re.search(r"task-(\d+)", body)
            job_id = f"task-{m.group(1)}" if m else "task"
            return {
                "content": f"[backgrounded as {job_id}; result arrives as follow-up; never poll]",
                "details": {"async": {"state": "running", "jobId": job_id, "type": "bash"}},
                "isError": False,
                "raw_hidden": True,
            }
        if status == "CANCELED" or body.strip() == "Step was canceled":
            return {"content": "Command was canceled.", "details": {}, "isError": True}
        processed = rewrite_refs(body) or ""
        note_prefix = ""
        tm = AGY_TRUNCATED_HEAD.match(processed)
        if tm:
            first_line = processed.split("\n", 1)[0]
            lm = re.search(r"local://[^\s\]]+", first_line)
            local_url = lm.group(0) if lm else None
            note_prefix = (
                f"[Output truncated in the middle; full output: {local_url}]\n\n"
                if local_url
                else "[Output truncated in the middle]\n\n"
            )
            processed = DURATION_LINE_RE.sub("", processed[tm.end() :], count=1)
        exit_match = AGY_EXIT_RE.match(processed)
        if not exit_match:
            if failed:
                return {"content": clean_error_text(processed), "details": {}, "isError": True}
            return {"content": note_prefix + processed, "details": {}, "isError": False}
        exit_code = int(exit_match.group(1))
        output = processed[exit_match.end() :].replace("\r\n", "\n")
        failed_exit = exit_code != 0
        details: Dict[str, Any] = {}
        if failed_exit:
            details["exitCode"] = exit_code
        if not output.strip():
            base = "(no output, exit code 0)" if exit_code == 0 else "(no output)"
        else:
            base = output.rstrip("\n")
        content = f"{base}\n\n[exit code {exit_code}]" if failed_exit else base
        return {"content": note_prefix + content, "details": details, "isError": failed or failed_exit}

    def parse_numbered_read(body: str) -> Optional[dict]:
        lines = body.split("\n")
        if not lines:
            return None
        header = lines[0]
        rest = lines[1:]
        total_lines = None
        truncated = False
        h_start = None
        h_end = None
        m = READ_SHOWING_RE.match(header)
        if m:
            h_start, h_end, total_lines = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            m2 = READ_PARTIAL_RE.match(header)
            if not m2:
                return None
            h_start, h_end, total_lines = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
            truncated = True
        while rest and rest[-1] == "":
            rest.pop()
        if not rest:
            return None
        # AGY numbers full-file reads (`N: text`) but range reads sometimes come back raw.
        numbered: List[Tuple[int, str]] = []
        all_numbered = True
        for idx, row in enumerate(rest):
            mm = READ_ROW_RE.match(row)
            if mm and int(mm.group(1)) == (h_start if h_start is not None else 1) + idx:
                numbered.append((int(mm.group(1)), mm.group(2)))
            else:
                all_numbered = False
                break
        if all_numbered and numbered:
            start = numbered[0][0]
            end = numbered[-1][0]
            raw = "\n".join(t for _, t in numbered)
        else:
            raw = "\n".join(rest)
            start = h_start if h_start is not None else 1
            end = start + len(rest) - 1
        return {"start": start, "end": end, "total": total_lines, "text": raw, "truncated": truncated}

    def translate_read_result(body: str, call_plan: dict, status: str, error: Optional[str], failed: bool,
                               step: dict, ts_iso: str) -> dict:
        orig_path = str(call_plan["args"].get("Path") or "")
        path = rewrite_refs(orig_path) or orig_path
        media = step.get("media")
        notes, images = media_parts(media, allow_images=True, step_index=step.get("step_index"))
        if failed or body.startswith(ERROR_PREFIX):
            msg = clean_error_text(body or (error or "Read failed"))
            parts = [{"type": "text", "text": rewrite_refs(msg) or msg}]
            parts.extend(images)
            parts.extend(notes)
            return {"content": parts, "details": None, "isError": True}
        parsed = parse_numbered_read(body)
        if parsed is not None:
            raw = rewrite_refs(parsed["text"]) or parsed["text"]
            content_text = raw
            if parsed["truncated"]:
                content_text += (
                    f"\n\n[Showing lines {parsed['start']}-{parsed['end']} of {parsed['total']}; "
                    "output truncated at the source byte limit.]"
                )
            parts: List[dict] = [{"type": "text", "text": content_text}]
            parts.extend(images)
            parts.extend(notes)
            line_numbers: List[Optional[int]] = list(range(parsed["start"], parsed["end"] + 1))
            details: Dict[str, Any] = {
                "displayContent": {"text": raw, "startLine": parsed["start"], "lineNumbers": line_numbers},
                "rowPrefixes": False,
                "meta": {"source": {"type": "path", "value": path}},
            }
            if parsed["total"] is not None:
                details["totalLines"] = parsed["total"]
            try:
                if orig_path and os.path.isfile(orig_path):
                    details["fileSize"] = os.path.getsize(orig_path)
            except Exception:
                pass
            return {"content": parts, "details": details, "isError": False}
        if body.strip() == "File is empty":
            return {"content": [{"type": "text", "text": "File is empty"}], "details": None, "isError": False}
        is_binary = body.startswith("Showing binary file") or body.startswith("Showing pages") or body.startswith("Showing page")
        if is_binary or images or notes:
            mime = None
            if isinstance(media, list):
                for item in media:
                    if isinstance(item, dict) and item.get("mime_type"):
                        mime = str(item["mime_type"])
                        break
            if images:
                mime = images[0].get("mimeType") or mime or "image/png"
                text = f"Read image file [{mime}]"
            elif mime == "application/pdf" or "application/pdf" in body or "Showing pages" in body or "Showing page" in body:
                text = "Read PDF file [application/pdf]"
            elif mime:
                text = f"Read binary file [{mime}]"
            else:
                text = rewrite_refs(body) or body
            parts = [{"type": "text", "text": text}]
            parts.extend(images)
            parts.extend(notes)
            details = {"meta": {"source": {"type": "path", "value": path}}} if path else None
            return {"content": parts, "details": details, "isError": False}
        # Fallback: cleaned text result.
        return {"content": [{"type": "text", "text": rewrite_refs(body) or body}], "details": None, "isError": failed}

    def parse_task_spawn_result(body: str) -> Optional[str]:
        m = re.search(r"\{[\s\S]*?\n\}", body)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
        except Exception:
            return None
        conv = obj.get("conversationId")
        return conv if isinstance(conv, str) else None

    def async_result_entry(job_id: str, job_type: str, status_word: str, body_text: Optional[str],
                           ts_iso: str, header_line: str, extra_job: Optional[dict] = None,
                           details_status: str = "completed") -> dict:
        """Build an OMP async-result custom_message entry."""
        lines_out = ["<system-notice>", header_line, "Resume your work using the result below."]
        if body_text is not None and body_text.strip():
            lines_out.extend(["", body_text.strip("\n")])
        lines_out.append("</system-notice>")
        job = {"jobId": job_id, "type": job_type, "status": details_status}
        if extra_job:
            job.update(extra_job)
        entry = {
            "type": "custom_message",
            "customType": "async-result",
            "content": rewrite_refs("\n".join(lines_out)) or "",
            "display": True,
            "attribution": "agent",
            "details": {
                "meta": {"source": {"type": "report", "value": "background job delivery"}},
                "jobs": [job],
            },
            "timestamp": ts_iso,
        }
        return entry

    def handle_system_message(content: str, step_index: Any, ts_iso: str) -> None:
        payload = extract_system_payload(content)
        if not payload:
            return
        if (
            payload.startswith("[plan review due]")
            or payload.startswith("[plan review]")
            or payload.startswith("Plan mode is off")
            or payload.startswith("Plan mode is on")
        ):
            add_hidden("system-message", {"stepIndex": step_index, "payload": payload}, ts_iso)
            stats["internal_hidden_system"] += 1
            return
        m = SYSTEM_MSG_PARSE_RE.match(payload)
        if not m:
            add_hidden("system-message", {"stepIndex": step_index, "payload": payload}, ts_iso)
            stats["internal_hidden_system"] += 1
            return
        msg_ts, sender, _priority, body = m.group(1), m.group(2), m.group(3), m.group(4)
        sender_task = re.match(r"^(.+)/task-(\d+)$", sender)
        if sender_task:
            job_id = f"task-{sender_task.group(2)}"
            m_fin = TASK_FINISHED_RE.match(body)
            if m_fin:
                rest = DURATION_LINE_RE.sub("", m_fin.group(2), count=1)
                rest = rewrite_refs(rest) or rest
                note_prefix = ""
                tm = AGY_TRUNCATED_HEAD.match(rest)
                if tm:
                    lm = re.search(r"local://[^\s\]]+", rest.split("\n", 1)[0])
                    local_url = lm.group(0) if lm else None
                    note_prefix = (
                        f"[Output truncated in the middle; full output: {local_url}]\n\n"
                        if local_url
                        else "[Output truncated in the middle]\n\n"
                    )
                    rest = DURATION_LINE_RE.sub("", rest[tm.end() :], count=1)
                exit_match = AGY_EXIT_RE.match(rest)
                extra: Dict[str, Any] = {}
                job_type = "task"
                details_status = "completed"
                if exit_match:
                    job_type = "bash"
                    exit_code = int(exit_match.group(1))
                    output = rest[exit_match.end() :].replace("\r\n", "\n").rstrip("\n")
                    if exit_code != 0:
                        details_status = "failed"
                        extra["exitCode"] = exit_code
                    if not output.strip():
                        output = "(no output, exit code 0)" if exit_code == 0 else "(no output)"
                    if exit_code != 0:
                        output = f"{output}\n\n[exit code {exit_code}]"
                    result_body = output
                else:
                    result_body = rest.strip("\n") if rest.strip() else "(no output)"
                if note_prefix:
                    result_body = note_prefix + result_body
                entry = async_result_entry(
                    job_id,
                    job_type,
                    "completed",
                    result_body,
                    ts_iso,
                    f"Background job {job_id} has completed.",
                    extra_job=extra,
                    details_status=details_status,
                )
                add_entry(entry)
                stats["system_async_results"] += 1
                return
            m_cancel = TASK_CANCELED_RE.match(body)
            if m_cancel:
                rest = m_cancel.group(2)
                rest = "\n".join(
                    ln for ln in rest.splitlines() if not ln.startswith("Log: ")
                ).strip()
                entry = async_result_entry(
                    job_id,
                    "bash",
                    "canceled",
                    rest or None,
                    ts_iso,
                    f"Background job {job_id} was canceled.",
                    details_status="cancelled",
                )
                add_entry(entry)
                stats["system_async_results"] += 1
                return
            m_run = TASK_RUNNING_RE.match(body)
            if m_run:
                seconds = m_run.group(1)
                cmd = m_run.group(2).strip()
                text = f"<system-notice>\nBackground job {job_id} is still running after {seconds}s: {cmd}\n</system-notice>"
                add_custom_message(
                    "background-notice",
                    text,
                    ts_iso,
                    details={"jobId": job_id, "seconds": int(seconds)},
                    display=True,
                )
                stats["system_background_notices"] += 1
                return
            # Fallback task-sender message.
            entry = async_result_entry(
                job_id,
                "task",
                "completed",
                body.strip(),
                ts_iso,
                f"Background job {job_id} delivered an update.",
                details_status="completed",
            )
            add_entry(entry)
            stats["system_async_results"] += 1
            return
        if sender == "system" and body.lstrip().startswith("[Notice]"):
            text = (
                "<system-notice>\nAll background jobs and subagents were stopped when the session restarted. "
                "Re-check status and restart jobs if needed.\n</system-notice>"
            )
            add_custom_message(
                "background-notice",
                text,
                ts_iso,
                details={"source": "restart"},
                display=True,
            )
            stats["system_background_notices"] += 1
            return
        # Subagent report (sender is a conversation id).
        agent_name = conv_names.get(sender) or f"Subagent-{sender[:8]}"
        body_clean = rewrite_refs(body.strip()) or body.strip()
        if sender in seen_agent_messages:
            header = f"Agent {agent_name} sent a follow-up message."
        else:
            header = f"Background job {agent_name} has completed."
            seen_agent_messages.add(sender)
        entry = async_result_entry(
            agent_name,
            "task",
            "completed",
            body_clean,
            ts_iso,
            header,
            details_status="completed",
        )
        add_entry(entry)
        stats["system_async_results"] += 1

    # ---------------- main step loop ---------------- #
    last_model = "gemini"
    fallback_ms = now_ms
    plan_exit_errors = 0

    for pos, step in enumerate(steps):
        stype = step.get("type") or "UNSPECIFIED"
        source = step.get("source") or ""
        status = step.get("status") or ""
        ts_iso = step.get("created_at") or now_iso
        ts_ms = iso_to_ms(ts_iso, fallback_ms)
        fallback_ms = max(fallback_ms, ts_ms)
        content = step.get("content") if isinstance(step.get("content"), str) else ""
        step_index = step.get("step_index")

        if stype == "USER_INPUT":
            found_requests = USER_REQUEST_RE.findall(content)
            text = "\n\n".join(found_requests).strip() if found_requests else content.strip()
            notes, images = media_parts(step.get("media"), allow_images=True, step_index=step_index)
            parts: List[dict] = []
            if text:
                parts.append({"type": "text", "text": rewrite_refs(text) or text})
            parts.extend(notes)
            parts.extend(images)
            if not parts:
                parts = [{"type": "text", "text": ""}]
            add_entry(
                {
                    "type": "message",
                    "timestamp": ts_iso,
                    "message": {
                        "role": "user",
                        "content": parts,
                        "attribution": "user",
                        "timestamp": ts_ms,
                    },
                }
            )
            stats["user"] += 1
            continue

        if stype == "PLANNER_RESPONSE":
            model_label = step.get("model") or last_model
            last_model = model_label
            blocks: List[dict] = []
            thinking = step.get("thinking") if isinstance(step.get("thinking"), str) else ""
            if thinking:
                blocks.append({"type": "thinking", "thinking": rewrite_refs(thinking) or thinking, "summary": False})
            if content:
                blocks.append({"type": "text", "text": rewrite_refs(content) or content})
            tcs = step.get("tool_calls") if isinstance(step.get("tool_calls"), list) else []
            for ordinal, tc in enumerate(tcs):
                if not isinstance(tc, dict):
                    continue
                name = tc.get("name")
                if not isinstance(name, str) or not name:
                    continue
                raw_args = tc.get("args")
                if not isinstance(raw_args, dict):
                    raw_args = {} if raw_args is None else {"_raw": raw_args}
                call_plan = build_plan_for_call(name, raw_args, pos, ordinal, step_index)
                pending.append(call_plan)
                if call_plan.get("call_id"):
                    call_block: Dict[str, Any] = {
                        "type": "toolCall",
                        "id": call_plan["call_id"],
                        "name": call_plan["omp_name"],
                        "arguments": call_plan["omp_args"],
                    }
                    if call_plan.get("intent"):
                        call_block["intent"] = call_plan["intent"]
                    blocks.append(call_block)
                    stats["tool_calls"] += 1
                if call_plan["kind"] in ("hidden", "plan_enter", "plan_exit"):
                    stats["internal_hidden_calls"] += 1
            if status in ("ERROR", "INVALID"):
                stop_reason = "error"
            elif status in ("CANCELED", "INTERRUPTED"):
                stop_reason = "aborted"
            else:
                stop_reason = "toolUse" if any(b.get("type") == "toolCall" for b in blocks) else "stop"
            if not blocks and stop_reason not in ("error", "aborted"):
                continue
            msg: Dict[str, Any] = {
                "role": "assistant",
                "content": blocks,
                "api": "antigravity-acp",
                "provider": "antigravity-cli",
                "model": model_label,
                "usage": step_usage(step),
                "stopReason": stop_reason,
                "timestamp": ts_ms,
            }
            if stop_reason == "error":
                msg["errorMessage"] = sanitize_agy_error(step.get("error") or (content or "Antigravity request failed"))
                stats["assistant_error"] += 1
            add_entry({"type": "message", "timestamp": ts_iso, "message": msg})
            stats["assistant"] += 1
            continue

        if stype == "GENERIC" and source == "MODEL":
            if not pending:
                stats["unknown_steps"] += 1
                add_hidden(
                    "orphan-result",
                    {"stepIndex": step_index, "status": status, "content": content[:4000]},
                    ts_iso,
                )
                continue
            call_plan = pending.pop(0)
            body = TOOL_OUTPUT_HEADER.sub("", content, count=1)
            failed = status in FAILED_STATUSES or bool(step.get("error"))
            if body.startswith(ERROR_PREFIX) or status == "ERROR":
                failed = True
            kind = call_plan["kind"]
            agy_name = call_plan["agy_name"]

            if kind in ("hidden", "plan_enter", "plan_exit"):
                if kind == "hidden":
                    add_hidden(
                        "tool",
                        {
                            "tool": agy_name,
                            "callStepIndex": call_plan["call_step_index"],
                            "resultStepIndex": step_index,
                            "args": call_plan["args"],
                            "status": status,
                            "error": step.get("error"),
                            "result": content,
                        },
                        ts_iso,
                    )
                elif kind == "plan_enter":
                    add_hidden(
                        "plan-enter",
                        {
                            "callStepIndex": call_plan["call_step_index"],
                            "resultStepIndex": step_index,
                            "reason": call_plan["args"].get("reason"),
                            "status": status,
                            "result": content,
                        },
                        ts_iso,
                    )
                    if not failed:
                        add_entry({"type": "mode_change", "timestamp": ts_iso, "mode": "plan"})
                        stats["mode_changes"] += 1
                elif kind == "plan_exit":
                    plan_text = call_plan["args"].get("plan")
                    plan_text = plan_text if isinstance(plan_text, str) else ""
                    if plan_text and not failed:
                        plan_name = write_plan_file(plan_text)
                        add_entry(
                            {
                                "type": "mode_change",
                                "timestamp": ts_iso,
                                "mode": "none",
                                "data": {"approvedPlanFilePath": f"local://{plan_name}"},
                            }
                        )
                        stats["mode_changes"] += 1
                        stats["plans"] += 1
                        add_hidden(
                            "plan-exit",
                            {
                                "callStepIndex": call_plan["call_step_index"],
                                "resultStepIndex": step_index,
                                "planFile": f"local://{plan_name}",
                                "planBytes": len(plan_text.encode("utf-8")),
                                "status": status,
                                "result": content,
                            },
                            ts_iso,
                        )
                    else:
                        plan_exit_errors += 1
                        add_hidden(
                            "plan-exit-error",
                            {
                                "callStepIndex": call_plan["call_step_index"],
                                "resultStepIndex": step_index,
                                "status": status,
                                "result": content,
                            },
                            ts_iso,
                        )
                continue

            call_id = call_plan["call_id"]
            omp_name = call_plan["omp_name"]

            if kind == "todo":
                if failed:
                    parts = [{"type": "text", "text": rewrite_refs(clean_error_text(body or str(step.get("error") or "Todo update failed"))) or ""}]
                    details = None
                    is_error = True
                else:
                    phases = call_plan["phases"]
                    parts = [{"type": "text", "text": format_todo_summary(phases)}]
                    details = {"op": "init", "phases": phases, "storage": "session"}
                    is_error = False
                    stats["todo_updates"] += 1
                result_msg: Dict[str, Any] = {
                    "role": "toolResult",
                    "toolCallId": call_id,
                    "toolName": "todo",
                    "content": parts,
                    "isError": is_error,
                    "timestamp": ts_ms,
                }
                if details is not None:
                    result_msg["details"] = details
                add_entry({"type": "message", "timestamp": ts_iso, "message": result_msg})
                stats["tool_results"] += 1
                continue

            if kind == "ask":
                questions = call_plan["questions"]
                if failed:
                    parts = [{"type": "text", "text": rewrite_refs(clean_error_text(body or str(step.get("error") or "Question failed"))) or ""}]
                    details = None
                    is_error = True
                else:
                    answers: Dict[str, str] = {}
                    for line in body.splitlines():
                        am = re.match(r"^A(\d+):\s*(.*)$", line)
                        if am:
                            answers[f"q{int(am.group(1))}"] = am.group(2).strip()
                    answer_details = []
                    for idx, q in enumerate(questions, 1):
                        key = f"q{idx}"
                        answer_details.append(
                            {
                                "name": key,
                                "question": str(q.get("question") or ""),
                                "answer": answers.get(key, ""),
                            }
                        )
                    content_text = "User answers:\n" + json.dumps(answers, ensure_ascii=False, indent=2)
                    parts = [{"type": "text", "text": rewrite_refs(content_text) or content_text}]
                    details = {"answers": answer_details}
                    is_error = False
                result_msg = {
                    "role": "toolResult",
                    "toolCallId": call_id,
                    "toolName": "ask",
                    "content": parts,
                    "isError": is_error,
                    "timestamp": ts_ms,
                }
                if details is not None:
                    result_msg["details"] = details
                add_entry({"type": "message", "timestamp": ts_iso, "message": result_msg})
                stats["tool_results"] += 1
                continue

            if kind == "task":
                agent_name = call_plan["agent_name"]
                if failed:
                    parts = [{"type": "text", "text": rewrite_refs(clean_error_text(body or str(step.get("error") or "Subagent failed"))) or ""}]
                    is_error = True
                else:
                    conv = parse_task_spawn_result(body)
                    if conv:
                        conv_names[conv] = agent_name
                    spawn_text = (
                        f"Spawned agent `{agent_name}` (job `{agent_name}`).\n"
                        "read proc:// lists jobs/services; read proc://<id> inspects status/output without consuming delivery; "
                        "write proc://<id>/kill with empty `content` cancels/stops.\n"
                        "Job IDs are process-local; delivered results expire shortly (~30s), unconsumed results within ~5min. "
                        "Agent output/transcripts remain readable at agent://<id> / history://<id>. write agent://<id> messages a live agent."
                    )
                    parts = [{"type": "text", "text": spawn_text}]
                    is_error = False
                    stats["task_spawns"] += 1
                result_msg = {
                    "role": "toolResult",
                    "toolCallId": call_id,
                    "toolName": "task",
                    "content": parts,
                    "isError": is_error,
                    "timestamp": ts_ms,
                }
                add_entry({"type": "message", "timestamp": ts_iso, "message": result_msg})
                stats["tool_results"] += 1
                continue

            # Visible standard/foreign tools.
            details: Any = None
            images: List[dict] = []
            notes: List[dict] = []
            if kind == "foreign":
                if failed:
                    text_out = clean_error_text(body or str(step.get("error") or "Tool failed"))
                else:
                    text_out = body
                parts = [{"type": "text", "text": rewrite_refs(text_out) or text_out}]
                is_error = failed
            elif omp_name == "read":
                res = translate_read_result(body, call_plan, status, step.get("error"), failed, step, ts_iso)
                parts = res["content"]
                details = res.get("details")
                is_error = res["isError"]
            elif omp_name == "bash":
                res = translate_bash_result(body, status, step.get("error"), failed)
                parts = [{"type": "text", "text": res["content"]}]
                details = res.get("details")
                is_error = res["isError"]
                if res.get("raw_hidden"):
                    add_hidden(
                        "tool",
                        {
                            "tool": agy_name,
                            "callStepIndex": call_plan["call_step_index"],
                            "resultStepIndex": step_index,
                            "reason": "background-start-preview",
                            "args": call_plan["args"],
                            "status": status,
                            "result": content,
                        },
                        ts_iso,
                    )
            elif omp_name == "write":
                if failed:
                    msg_text = clean_error_text(body or str(step.get("error") or "Write failed"))
                    parts = [{"type": "text", "text": rewrite_refs(msg_text) or msg_text}]
                    details = None
                    is_error = True
                else:
                    file_path = str(call_plan["omp_args"].get("path") or call_plan["args"].get("Path") or "")
                    content_text = call_plan["omp_args"].get("content")
                    n_bytes = len(content_text.encode("utf-8")) if isinstance(content_text, str) else 0
                    parts = [{"type": "text", "text": f"Successfully wrote {n_bytes} bytes to {file_path}"}]
                    details = {"resolvedPath": file_path}
                    is_error = False
            elif omp_name == "edit":
                if failed:
                    msg_text = clean_error_text(body or str(step.get("error") or "Edit failed"))
                    parts = [{"type": "text", "text": rewrite_refs(msg_text) or msg_text}]
                    is_error = True
                else:
                    parts = [{"type": "text", "text": rewrite_refs(body) or body}]
                    is_error = False
                details = None
            elif omp_name == "web_search":
                if failed:
                    msg_text = clean_error_text(body or str(step.get("error") or "Web search failed"))
                    parts = [{"type": "text", "text": rewrite_refs(msg_text) or msg_text}]
                    is_error = True
                else:
                    cleaned = SEARCH_PREAMBLE_RE.sub("", body, count=1)
                    parts = [{"type": "text", "text": rewrite_refs(cleaned) or cleaned}]
                    is_error = False
                details = None
            else:
                parts = [{"type": "text", "text": rewrite_refs(body) or body}]
                is_error = failed

            # Attach media from the tool result step (for non-read tools as well).
            if omp_name != "read":
                notes, images = media_parts(step.get("media"), allow_images=True, step_index=step_index)
                if notes:
                    parts.extend(notes)
                if images:
                    parts.extend(images)
            if not parts:
                parts = [{"type": "text", "text": ""}]
            result_msg = {
                "role": "toolResult",
                "toolCallId": call_id,
                "toolName": omp_name,
                "content": parts,
                "isError": bool(is_error),
                "timestamp": ts_ms,
            }
            if details is not None:
                result_msg["details"] = details
            add_entry({"type": "message", "timestamp": ts_iso, "message": result_msg})
            stats["tool_results"] += 1
            continue

        if stype == "SYSTEM_MESSAGE":
            if not content:
                continue
            handle_system_message(content, step_index, ts_iso)
            continue

        if stype == "CHECKPOINT":
            cleaned = sanitize_summary(clean_checkpoint_summary(content))
            if not cleaned:
                cleaned = "Context compacted by Antigravity."
            eid = new_id()
            inp = int(step.get("input_tokens") or 0)
            out = int(step.get("output_tokens") or 0)
            cr = int(step.get("cache_read_tokens") or 0)
            entry = {
                "type": "compaction",
                "summary": cleaned,
                "shortSummary": "Context summary",
                "firstKeptEntryId": eid,
                "tokensBefore": inp + cr,
                "details": {
                    "source": "antigravity",
                    "stepIndex": step_index,
                    "inputTokens": inp,
                    "outputTokens": out,
                    "cacheReadTokens": cr,
                },
                "timestamp": ts_iso,
            }
            used_ids.add(eid)
            entry["id"] = eid
            entry["parentId"] = parent_id
            lines.append(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
            parent_id = eid
            stats["checkpoints"] += 1
            continue

        if stype == "ERROR_MESSAGE":
            notes, _ = media_parts(step.get("media"), allow_images=False, step_index=step_index)
            msg = {
                "role": "assistant",
                "content": notes,
                "api": "antigravity-acp",
                "provider": "antigravity-cli",
                "model": last_model,
                "usage": dict(EMPTY_USAGE),
                "stopReason": "error",
                "errorMessage": sanitize_agy_error(step.get("error") or content or "Antigravity request failed"),
                "timestamp": ts_ms,
            }
            add_entry({"type": "message", "timestamp": ts_iso, "message": msg})
            stats["error_messages"] += 1
            stats["assistant_error"] += 1
            continue

        # Unknown/unmapped AGY step: keep raw in a hidden custom entry.
        step_copy = {k: v for k, v in step.items() if k != "media"}
        add_hidden("unmapped-step", {"step": step_copy}, ts_iso)
        stats["unknown_steps"] += 1

    if pending:
        warnings.append(f"{len(pending)} tool calls had no AGY result; dropped/recorded")
        add_hidden(
            "unanswered-tool-calls",
            {"calls": [{"tool": p["agy_name"], "callStepIndex": p["call_step_index"]} for p in pending]},
            now_iso,
        )

    # trailing model change: resume with the user's current OMP default model (when detected)
    if model:
        add_entry({"type": "model_change", "timestamp": now_iso, "model": model, "resolvedModelIsFallback": False})

    if len(sources) == 1:
        origin_desc = f"Antigravity 会话 {cid} 无损导入 OMP 原生格式"
    else:
        joined = " + ".join(f"{s['id']}（{s['title'] or '无标题'}）" for s in sources)
        origin_desc = f"Antigravity 连续会话 {joined} 无损合并导入 OMP 原生格式"
    note_text = (
        "[迁移说明 / Migration note]\n"
        f"本会话从 {origin_desc}：历史工具调用与结果已转换为 OMP 工具"
        "（read / bash / write / edit / todo / task / web_search / ask），计划已还原为 OMP 计划模式，"
        "压缩摘要已还原为 OMP 压缩点。\n"
        "Antigravity 的后台任务与子代理不会在 OMP 中继续运行，继续工作前请检查并按需重新启动。\n"
        "原始记录与任务输出归档在 local://antigravity-archive/（含 manifest.json）。"
    )
    add_custom_message("session-migration-note", note_text, now_iso, details=None, display=True)

    # ---------------- archive raw transcript + manifest ---------------- #
    try:
        for source in sources:
            sub = archive_dir / "sources" / source["id"]
            sub.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source["transcript"], sub / source["transcript"].name)
            compact_p = source["brain"] / ".system_generated" / "logs" / "transcript.jsonl"
            if compact_p.is_file() and compact_p != source["transcript"]:
                shutil.copy2(compact_p, sub / compact_p.name)
    except Exception as exc:
        warnings.append(f"archive transcript copy failed: {exc}")

    # ---------------- validation ---------------- #
    validation_errors: List[str] = []
    parsed_entries: List[dict] = []
    for ln in lines[2:]:
        try:
            parsed_entries.append(json.loads(ln))
        except Exception:
            validation_errors.append("invalid JSON line")
    call_ids: List[str] = []
    result_ids: List[str] = []
    conv_msgs: List[dict] = []
    for e in parsed_entries:
        t = e.get("type")
        if t == "message":
            m = e.get("message") or {}
            if m.get("role") == "assistant":
                for b in m.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "toolCall":
                        call_ids.append(b["id"])
                conv_msgs.append({"role": "assistant", "calls": [b["id"] for b in (m.get("content") or []) if isinstance(b, dict) and b.get("type") == "toolCall"]})
            elif m.get("role") == "toolResult":
                result_ids.append(m.get("toolCallId"))
                conv_msgs.append({"role": "toolResult", "id": m.get("toolCallId")})
            elif m.get("role") == "user":
                conv_msgs.append({"role": "user"})
        elif t == "custom_message":
            conv_msgs.append({"role": "custom"})
    if sorted(call_ids) != sorted(result_ids):
        missing = set(call_ids) - set(result_ids)
        extra = set(result_ids) - set(call_ids)
        validation_errors.append(f"tool call pairing mismatch: missing={len(missing)} extra={len(extra)}")
    if len(set(result_ids)) != len(result_ids):
        validation_errors.append("duplicate toolResult toolCallId")
    # Check toolCall -> toolResult adjacency in message stream.
    i = 0
    while i < len(conv_msgs):
        cm = conv_msgs[i]
        if cm["role"] == "assistant" and cm["calls"]:
            need = list(cm["calls"])
            j = i + 1
            got: List[str] = []
            while j < len(conv_msgs) and conv_msgs[j]["role"] == "toolResult":
                got.append(conv_msgs[j]["id"])
                j += 1
            if got != need:
                validation_errors.append(f"toolResult order mismatch after assistant turn at message {i}: need {len(need)} got {len(got)}")
            i = j
        else:
            i += 1
    # Check visible text for leftover AGY compaction boilerplate & internal references.
    for e in parsed_entries:
        if e.get("type") == "compaction":
            s = e.get("summary") or ""
            for pat in FORBIDDEN_SUMMARY_PATTERNS:
                if pat in s:
                    validation_errors.append(f"compaction summary contains leftover {pat!r}")
        if e.get("type") in ("message", "custom_message"):
            blob = json.dumps(e, ensure_ascii=False)
            for marker in (".system_generated/steps/", ".system_generated\\steps\\", ".system_generated/tasks/", ".system_generated\\tasks\\"):
                if marker in blob:
                    validation_errors.append(f"visible entry still references {marker}")
                    break
            if ".user_uploaded/" in blob or ".user_uploaded\\\\" in blob:
                validation_errors.append("visible entry still references AGY .user_uploaded path")
            m = e.get("message") or {}
            if m.get("role") == "toolResult" and m.get("toolName") in ("read", "bash"):
                txt = "".join(
                    part.get("text", "")
                    for part in (m.get("content") or [])
                    if isinstance(part, dict) and part.get("type") == "text"
                )
                if txt.startswith(("Showing lines ", "Partial read (lines ", "Showing binary file", "Showing pages ")):
                    validation_errors.append(f"visible {m.get('toolName')} result still has AGY header")
    for pf in plan_files:
        if not (local_dir / pf["file"]).is_file():
            validation_errors.append(f"plan file missing: {pf['file']}")
    if validation_errors:
        for ve in validation_errors[:20]:
            warnings.append("VALIDATION: " + ve)

    # ---------------- write session atomically ---------------- #
    fd, tmp_name = None, None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".lossless_", suffix=".jsonl", dir=str(out_dir))
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp_name, out_path)
    except Exception:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise

    manifest = {
        "converter": "agy-to-omp",
        "version": 2,
        "generatedAt": now_iso,
        "source": {
            "format": "antigravity",
            "conversationId": cids[0],
            "conversationIds": cids,
            "title": src["title"],
            "titles": [s["title"] for s in sources],
            "workspace": workspace,
            "transcript": str(src["transcript"]),
            "transcriptBytes": sum(s["transcript"].stat().st_size for s in sources),
            "compactTranscript": any(s["compact"] for s in sources),
            "sessions": [
                {
                    "conversationId": s["id"],
                    "title": s["title"],
                    "workspace": s["workspace"],
                    "transcript": str(s["transcript"]),
                    "transcriptBytes": s["transcript"].stat().st_size,
                    "compactTranscript": s["compact"],
                    "archive": f"local://antigravity-archive/sources/{s['id']}/{s['transcript'].name}",
                }
                for s in sources
            ],
        },
        "target": {
            "format": "omp",
            "sessionId": session_id,
            "sessionPath": str(out_path),
            "cwd": target_cwd,
            "title": title,
            "model": model,
            "sessionFileBytes": out_path.stat().st_size,
        },
        "counts": stats,
        "blobs": {"copied": blobs.copied, "alreadyPresent": blobs.existing, "uniqueImages": len(blobs.cache)},
        "plans": plan_files,
        "archive": {
            "root": "local://antigravity-archive/",
            "filesCopied": len(copied_refs) + len(copied_attach),
            "stepTaskFiles": [f"{k[0]}/{k[1]}/{k[2]}" for k in sorted(copied_refs.keys())],
            "attachFiles": sorted(copied_attach.values()),
        },
        "warnings": warnings,
        "entries": len(lines) - 2,
    }
    (archive_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    result = {
        "status": "ok" if not validation_errors else "ok_with_warnings",
        "mode": "lossless-native-v2",
        "source_id": cid,
        "source_ids": cids,
        "source_title": src["title"],
        "source_sessions": [{"id": s["id"], "title": s["title"]} for s in sources],
        "omp_session_id": session_id,
        "omp_session_path": str(out_path),
        "artifact_dir": str(artifact_dir),
        "cwd": target_cwd,
        "title": title,
        "model": model,
        "session_bytes": out_path.stat().st_size,
        "entries": len(lines) - 2,
        "counts": stats,
        "plans": plan_files,
        "validation_errors": validation_errors,
        "warnings": warnings,
        "blobs_copied": blobs.copied,
        "resume_command": f'cd "{target_cwd}" && omp -r {session_id}',
    }
    return result


# ============================================================================
# MCP tools
# ============================================================================
MCP_SERVER_INFO = {"name": SERVER_NAME, "version": SERVER_VERSION}
MCP_SERVER_INSTRUCTIONS = (
    "agy-to-omp converts local Google Antigravity (agy) conversations into native oh-my-pi (omp) "
    "v3 .jsonl sessions. Call list_agy_sessions to inspect available AGY conversations, then call "
    "agy_to_omp with one or more conversation IDs (chronological order; use multiple IDs to merge a "
    "base session and its continuation) plus a title. The conversion is offline, lossless, never "
    "calls an LLM, creates a brand-new OMP session, and returns the new session ID, path, counts, "
    "validation result, and resume command."
)

MCP_TOOLS: List[dict] = [
    {
        "name": "list_agy_sessions",
        "description": (
            "List local Google Antigravity (agy) conversations, newest first, with conversation ID, "
            "title, preview, step count, last-modified time, workspace path, and whether a readable "
            "transcript exists. Use this before agy_to_omp to discover selectors."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                    "description": "Maximum number of conversations to return (default 20).",
                },
                "query": {
                    "type": "string",
                    "description": "Optional case-insensitive substring filter on conversation ID, title, or preview.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional workspace directory filter (matches the AGY conversation workspace).",
                },
                "agy_dir": {
                    "type": "string",
                    "description": "Optional Antigravity data directory (default: $AGY_DATA_DIR or ~/.gemini/antigravity).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "agy_to_omp",
        "description": (
            "Convert one or more Google Antigravity (agy) conversations into a single complete native "
            "oh-my-pi (omp) v3 session .jsonl under ~/.omp/agent/sessions/<encoded-cwd>/. Translates "
            "AGY tool calls/results into native OMP tools (read/bash/edit/write/todo/task/web_search/ask), "
            "restores AGY plans as native OMP plan mode files, converts AGY compaction checkpoints into "
            "cleaned OMP compaction entries, turns AGY system messages into OMP async-result/background "
            "notices, hides AGY-internal mechanics in invisible custom entries, archives raw transcripts "
            "and logs under local://antigravity-archive/, and optionally merges continuation conversations "
            "in chronological order. Returns the new OMP session ID, path, counts, validation result, "
            "and an `omp -r <id>` resume command."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sessions": {
                    "description": (
                        "AGY conversation ID, ID prefix, title substring, or 'latest'. Pass an array of "
                        "selectors in chronological order to merge a base session and its continuation."
                    ),
                    "anyOf": [
                        {"type": "string", "minLength": 1},
                        {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1},
                    ],
                },
                "title": {
                    "type": "string",
                    "description": "Title for the new OMP session, e.g. 'Imported Session'.",
                },
                "target_cwd": {
                    "type": "string",
                    "description": "Workspace directory for the target OMP session (default: source AGY workspace).",
                },
                "agy_dir": {
                    "type": "string",
                    "description": "Optional Antigravity data directory (default: $AGY_DATA_DIR or ~/.gemini/antigravity).",
                },
            },
            "required": ["sessions"],
            "additionalProperties": False,
        },
    },
]


def list_agy_sessions(
    limit: int = 20,
    query: Optional[str] = None,
    cwd: Optional[str] = None,
    agy_dir_arg: Optional[str] = None,
) -> List[dict]:
    """List local Antigravity conversations, newest first."""
    agy_dir = Path(agy_dir_arg).expanduser() if agy_dir_arg else detect_agy_dir()
    rows = load_summaries(agy_dir)
    out: List[dict] = []
    q = query.lower().strip() if isinstance(query, str) and query.strip() else None
    cwd_filter = normalize_cwd(cwd).lower() if isinstance(cwd, str) and cwd.strip() else None
    seen_ids = set()

    def inspect(cid: str, title: str, preview: str, step_count: int, last_modified: str,
                workspace: str, parent_id: str) -> Optional[dict]:
        brain = agy_dir / "brain" / cid
        full_p = brain / ".system_generated" / "logs" / "transcript_full.jsonl"
        compact_p = brain / ".system_generated" / "logs" / "transcript.jsonl"
        transcript = full_p if full_p.is_file() else (compact_p if compact_p.is_file() else None)
        item = {
            "conversation_id": cid,
            "title": title,
            "preview": preview[:240],
            "step_count": step_count,
            "last_modified_time": last_modified,
            "workspace": workspace,
            "parent_conversation_id": parent_id,
            "has_transcript": transcript is not None,
            "transcript_format": ("full" if transcript == full_p else ("compact" if transcript else None)),
            "transcript_path": str(transcript) if transcript else None,
        }
        if q and not any(q in str(item.get(k, "")).lower() for k in ("conversation_id", "title", "preview")):
            return None
        if cwd_filter:
            if not workspace:
                return None
            if normalize_cwd(workspace).lower() != cwd_filter:
                return None
        return item

    for r in rows:
        cid = str(r.get("conversation_id") or "")
        if not cid or cid in seen_ids:
            continue
        seen_ids.add(cid)
        workspace = ""
        try:
            uris = json.loads(r.get("workspace_uris") or "[]")
            if isinstance(uris, list) and uris:
                workspace = decode_file_uri_windows(str(uris[0]))
        except Exception:
            pass
        item = inspect(
            cid,
            str(r.get("title") or ""),
            str(r.get("preview") or ""),
            int(r.get("step_count") or 0),
            str(r.get("last_modified_time") or ""),
            workspace,
            str(r.get("parent_conversation_id") or ""),
        )
        if item:
            out.append(item)

    # Fallback for brain dirs missing from conversation_summaries.db.
    brain_root = agy_dir / "brain"
    if brain_root.is_dir():
        for brain in sorted(brain_root.iterdir()):
            cid = brain.name
            if not brain.is_dir() or cid in seen_ids:
                continue
            transcript = brain / ".system_generated" / "logs" / "transcript_full.jsonl"
            if not transcript.is_file():
                transcript = brain / ".system_generated" / "logs" / "transcript.jsonl"
            if not transcript.is_file():
                continue
            if cwd_filter:
                continue
            try:
                mtime = dt.datetime.fromtimestamp(transcript.stat().st_mtime, dt.timezone.utc)
                mtime_s = mtime.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                mtime_s = ""
            item = inspect(cid, "", "", 0, mtime_s, "", "")
            if item:
                seen_ids.add(cid)
                out.append(item)

    def sort_key(item: dict) -> Tuple[str, int]:
        return (str(item.get("last_modified_time") or ""), int(item.get("step_count") or 0))

    out.sort(key=sort_key, reverse=True)
    try:
        limit_i = max(1, min(int(limit), 200))
    except Exception:
        limit_i = 20
    return out[:limit_i]


def handle_mcp_tool_call(name: str, arguments: Optional[dict]) -> dict:
    args = arguments if isinstance(arguments, dict) else {}
    try:
        if name == "list_agy_sessions":
            try:
                limit_v = int(args.get("limit", 20) or 20)
            except Exception:
                limit_v = 20
            rows = list_agy_sessions(
                limit=limit_v,
                query=args.get("query"),
                cwd=args.get("cwd"),
                agy_dir_arg=args.get("agy_dir"),
            )
            payload = {"count": len(rows), "sessions": rows}
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                "isError": False,
            }
        if name == "agy_to_omp":
            raw_sessions = args.get("sessions")
            if raw_sessions is None or raw_sessions == "" or raw_sessions == []:
                raise ValueError("`sessions` is required (a selector string or a list of selectors)")
            res = convert_sessions(
                raw_sessions,
                title=args.get("title"),
                target_cwd=args.get("target_cwd"),
                agy_dir_arg=args.get("agy_dir"),
            )
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                "isError": bool(res.get("validation_errors")),
            }
        raise ValueError(f"Unknown tool: {name}")
    except Exception as exc:
        return {
            "content": [{"type": "text", "text": f"Error in {name}: {exc}"}],
            "isError": True,
        }


class MCPStdioServer:
    """Minimal stdio MCP server (newline-delimited JSON with optional Content-Length framing)."""

    def __init__(self) -> None:
        self.use_content_length = False

    def read_message(self) -> Optional[Dict[str, Any]]:
        stdin = sys.stdin.buffer
        while True:
            line = stdin.readline()
            if not line:
                return None
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.lower().startswith(b"content-length:"):
                self.use_content_length = True
                try:
                    length = int(stripped.split(b":", 1)[1].strip())
                except Exception:
                    return None
                while True:
                    hdr = stdin.readline()
                    if not hdr or hdr.strip() == b"":
                        break
                body = stdin.read(length)
                if not body:
                    return None
                return json.loads(body.decode("utf-8"))
            return json.loads(stripped.decode("utf-8"))

    def write_message(self, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        stdout = sys.stdout.buffer
        if self.use_content_length:
            stdout.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
        else:
            stdout.write(raw + b"\n")
        stdout.flush()

    def run(self) -> None:
        while True:
            try:
                msg = self.read_message()
            except Exception as exc:
                sys.stderr.write(f"[agy-to-omp] read error: {exc}\n")
                sys.stderr.flush()
                continue
            if msg is None:
                break
            req_id = msg.get("id")
            method = msg.get("method", "")
            params = msg.get("params") or {}
            # Notifications have no id -> no response.
            if req_id is None:
                if method == "exit":
                    break
                continue
            try:
                if method == "initialize":
                    proto = params.get("protocolVersion") or "2025-06-18"
                    result: Dict[str, Any] = {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": MCP_SERVER_INFO,
                        "instructions": MCP_SERVER_INSTRUCTIONS,
                    }
                    self.write_message({"jsonrpc": "2.0", "id": req_id, "result": result})
                elif method == "ping":
                    self.write_message({"jsonrpc": "2.0", "id": req_id, "result": {}})
                elif method == "tools/list":
                    self.write_message({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
                elif method == "tools/call":
                    tool_name = str(params.get("name") or "")
                    tool_args = params.get("arguments") or {}
                    tool_res = handle_mcp_tool_call(tool_name, tool_args)
                    self.write_message({"jsonrpc": "2.0", "id": req_id, "result": tool_res})
                elif method == "shutdown":
                    self.write_message({"jsonrpc": "2.0", "id": req_id, "result": {}})
                else:
                    self.write_message(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32601, "message": f"Method not found: {method}"},
                        }
                    )
            except Exception as exc:
                sys.stderr.write(f"[agy-to-omp] error handling {method}: {traceback.format_exc()}\n")
                sys.stderr.flush()
                self.write_message(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}
                )


def run_mcp_server() -> int:
    MCPStdioServer().run()
    return 0


# ============================================================================
# OMP MCP config installer
# ============================================================================
def mcp_config_path(scope: str = "user", project_dir: Optional[str] = None) -> Path:
    if scope == "project":
        base = Path(project_dir).expanduser().resolve() if project_dir else Path.cwd()
        return base / ".omp" / "mcp.json"
    return agent_dir() / "mcp.json"


def install_mcp(scope: str = "user", project_dir: Optional[str] = None) -> dict:
    cfg_path = mcp_config_path(scope, project_dir)
    script_path = str(Path(__file__).resolve())
    cfg: dict = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"Existing MCP config is not valid JSON ({cfg_path}): {exc}")
        if not isinstance(loaded, dict):
            raise ValueError(f"Existing MCP config must be a JSON object: {cfg_path}")
        cfg = loaded
    cfg.setdefault("$schema", MCP_SCHEMA_URL)
    servers = cfg.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    entry = {
        "type": "stdio",
        "command": sys.executable,
        "args": [script_path],
        "enabled": True,
        "timeout": 300000,
    }
    servers[SERVER_NAME] = entry
    cfg["mcpServers"] = servers
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_name(f"{cfg_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, cfg_path)
    return {
        "status": "installed",
        "server_name": SERVER_NAME,
        "config_path": str(cfg_path),
        "scope": scope,
        "entry": entry,
        "restart_required": True,
        "next_step": "Restart OMP (or start a new OMP process), then ask the agent to call list_agy_sessions.",
    }


def uninstall_mcp(scope: str = "user", project_dir: Optional[str] = None) -> dict:
    cfg_path = mcp_config_path(scope, project_dir)
    if not cfg_path.is_file():
        return {"status": "not_found", "config_path": str(cfg_path)}
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Existing MCP config is not valid JSON ({cfg_path}): {exc}")
    servers = cfg.get("mcpServers") if isinstance(cfg, dict) else None
    removed = False
    if isinstance(servers, dict) and SERVER_NAME in servers:
        del servers[SERVER_NAME]
        removed = True
    if removed:
        tmp_path = cfg_path.with_name(f"{cfg_path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, cfg_path)
    return {"status": "removed" if removed else "not_present", "config_path": str(cfg_path)}


# ============================================================================
# CLI
# ============================================================================
CLI_HELP = f"""{SERVER_NAME} {SERVER_VERSION} - lossless Antigravity (agy) -> oh-my-pi (omp) converter + MCP server

Usage:
  agy_to_omp_mcp.py                       Start the stdio MCP server (default; used by OMP)
  agy_to_omp_mcp.py mcp                   Start the stdio MCP server explicitly
  agy_to_omp_mcp.py list [options]        List local AGY conversations
  agy_to_omp_mcp.py convert <selector>... [options]
                                          Convert one or more AGY conversations into one OMP session
  agy_to_omp_mcp.py install-mcp [options]
                                          Register this server in OMP's mcp.json
  agy_to_omp_mcp.py uninstall-mcp [options]
                                          Remove this server from OMP's mcp.json

Selectors: full conversation ID, ID prefix, title substring, or 'latest'.
Pass multiple selectors in chronological order to merge a base session + continuation.

Options:
  list:      --limit N  --query TEXT  --cwd DIR  --agy-dir DIR  --json
  convert:   --title TEXT  --target-cwd DIR  --agy-dir DIR  --json
  install:   --scope user|project  --project-dir DIR  --json
  uninstall: --scope user|project  --project-dir DIR  --json

Examples:
  python agy_to_omp_mcp.py list --limit 10
  python agy_to_omp_mcp.py convert latest --title "Imported Session"
  python agy_to_omp_mcp.py convert 11111111-2222-3333-4444-555555555555 aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee --title "Merged Session"
  python agy_to_omp_mcp.py install-mcp
"""


def _cli_print_sessions(rows: List[dict]) -> None:
    if not rows:
        print("No Antigravity conversations found.")
        return
    print(f"{'ID':<38} {'UPDATED':<20} {'STEPS':>6}  TITLE / WORKSPACE")
    for r in rows:
        title = (r.get("title") or "").replace("\n", " ")[:70]
        ws = (r.get("workspace") or "").replace("\n", " ")[:70]
        stamp = str(r.get("last_modified_time") or "")[:19]
        print(f"{r.get('conversation_id',''):<38} {stamp:<20} {int(r.get('step_count') or 0):>6}  {title}")
        if ws:
            print(f"{'':<38} {'':<20} {'':>6}  cwd: {ws}")


def cli_main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("mcp", "serve"):
        return run_mcp_server()
    cmd = argv[0]
    rest = argv[1:]
    if cmd in ("-h", "--help", "help"):
        print(CLI_HELP)
        return 0
    if cmd in ("-V", "--version", "version"):
        print(f"{SERVER_NAME} {SERVER_VERSION}")
        return 0
    if cmd == "list":
        ap = argparse.ArgumentParser(prog="agy-to-omp list", description="List local Antigravity conversations.")
        ap.add_argument("--limit", type=int, default=20)
        ap.add_argument("--query")
        ap.add_argument("--cwd")
        ap.add_argument("--agy-dir")
        ap.add_argument("--json", action="store_true")
        a = ap.parse_args(rest)
        rows = list_agy_sessions(limit=a.limit, query=a.query, cwd=a.cwd, agy_dir_arg=a.agy_dir)
        if a.json:
            print(json.dumps({"count": len(rows), "sessions": rows}, ensure_ascii=False, indent=2))
        else:
            _cli_print_sessions(rows)
        return 0
    if cmd == "convert":
        ap = argparse.ArgumentParser(prog="agy-to-omp convert", description="Convert AGY conversation(s) to OMP.")
        ap.add_argument("sessions", nargs="+", help="AGY session selector(s), chronological order when merging")
        ap.add_argument("--title", help="Title for the new OMP session")
        ap.add_argument("--target-cwd", help="Workspace dir for the new OMP session")
        ap.add_argument("--agy-dir", help="Antigravity data dir")
        ap.add_argument("--json", action="store_true", help="Print JSON result (default)")
        a = ap.parse_args(rest)
        res = convert_sessions(a.sessions, title=a.title, target_cwd=a.target_cwd, agy_dir_arg=a.agy_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if cmd == "install-mcp":
        ap = argparse.ArgumentParser(prog="agy-to-omp install-mcp")
        ap.add_argument("--scope", choices=["user", "project"], default="user")
        ap.add_argument("--project-dir")
        ap.add_argument("--json", action="store_true")
        a = ap.parse_args(rest)
        res = install_mcp(scope=a.scope, project_dir=a.project_dir)
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"Installed MCP server '{res['server_name']}' in {res['config_path']}")
            print(f"  command: {res['entry']['command']}")
            print(f"  args:    {res['entry']['args']}")
            print("Restart OMP to load the server.")
        return 0
    if cmd == "uninstall-mcp":
        ap = argparse.ArgumentParser(prog="agy-to-omp uninstall-mcp")
        ap.add_argument("--scope", choices=["user", "project"], default="user")
        ap.add_argument("--project-dir")
        ap.add_argument("--json", action="store_true")
        a = ap.parse_args(rest)
        res = uninstall_mcp(scope=a.scope, project_dir=a.project_dir)
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"{res['status']}: {res['config_path']}")
        return 0
    print(f"Unknown command: {cmd}\n", file=sys.stderr)
    print(CLI_HELP, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(cli_main())

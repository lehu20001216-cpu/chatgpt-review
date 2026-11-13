#!/usr/bin/env python3
"""Persistent task workflow and browser exchange coordinator for chatgpt-review.

CLI Commands:
- start: Initialize a persistent workflow task bound to current git HEAD.
- status: Display current task stage, round, commit, model, and next action.
- record-work: Record real commit SHA and structured test evidence before review exchange.
- exchange: Perform browser exchange with ChatGPT, parse JSON response, advance stage.
- resume: Recover after restart, or continue across chat sessions preserving context.
- decide: Record the user's decision about the latest saved GPT feedback.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from .browser_relay import (
        BrowserRelay,
        BrowserRelayError,
        normalize_model_identifier,
        validate_chatgpt_origin,
        validate_conversation_url,
    )
    from .relay import POINTER_MARKER, project_root, start_task
except ImportError:
    SCRIPT_DIR = Path(__file__).resolve().parent
    sys.path.insert(0, str(SCRIPT_DIR))
    from browser_relay import (
        BrowserRelay,
        BrowserRelayError,
        normalize_model_identifier,
        validate_chatgpt_origin,
        validate_conversation_url,
    )
    from relay import POINTER_MARKER, project_root, start_task

# State Machine Stages
STAGE_WAITING_PLAN = "WAITING_PLAN"  # 待计划
STAGE_WAITING_EXECUTION = "WAITING_EXECUTION"  # 待执行
STAGE_WAITING_REVIEW = "WAITING_REVIEW"  # 待审查
STAGE_WAITING_FIX_OR_DIAGNOSIS = "WAITING_FIX_OR_DIAGNOSIS"  # 待修复或诊断
STAGE_WAITING_USER_DECISION = "WAITING_USER_DECISION"  # 等待用户决定
STAGE_WAITING_ACCEPTANCE_DONE = "WAITING_ACCEPTANCE_DONE"  # 待验收完成
STAGE_BLOCKED = "BLOCKED"  # 阻塞
STAGE_PAUSED_LIMIT_EXCEEDED = "PAUSED_LIMIT_EXCEEDED"  # 超限暂停
STAGE_SIMULATED_TEST_PASSED = "SIMULATED_TEST_PASSED"  # 模拟测试通过（非生产验收）
STAGE_USER_FINISHED = "USER_FINISHED"
STAGE_ABORTED = "ABORTED"

# Decision enum constants
DECISION_PLAN_READY = "PLAN_READY"
DECISION_CHANGES_REQUESTED = "CHANGES_REQUESTED"
DECISION_ACCEPTED = "ACCEPTED"
DECISION_NEEDS_INPUT = "NEEDS_INPUT"
DECISION_BLOCKED = "BLOCKED"
VALID_DECISIONS = {
    DECISION_PLAN_READY,
    DECISION_CHANGES_REQUESTED,
    DECISION_ACCEPTED,
    DECISION_NEEDS_INPUT,
    DECISION_BLOCKED,
}

BLOCKING_SEVERITIES = {"P0", "P1"}
VALID_SEVERITIES = {"P0", "P1", "P2", "P3"}
VALID_USER_DECISIONS = {"CONTINUE", "FINISH", "ABORT"}


class WorkflowError(Exception):
    """Base exception for workflow operations."""


class DeliveryError(WorkflowError):
    """Raised when message delivery fails or content collision occurs."""


class WorkflowBusyError(WorkflowError):
    """Raised when task is locked by another process (exit code 5)."""


class TaskLock:
    """Inter-process file lock for per-task single-writer mutual exclusion."""

    def __init__(self, task_dir: Path):
        self.lock_path = task_dir / ".workflow.lock"
        self._fd: Optional[int] = None
        self._file_obj: Optional[Any] = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._file_obj = open(self.lock_path, "a+b")
            self._fd = self._file_obj.fileno()
        except OSError as exc:
            raise WorkflowError(f"Could not open task lock file {self.lock_path}: {exc}") from exc

        if sys.platform == "win32":
            import msvcrt
            try:
                self._file_obj.seek(0)
                msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
            except (OSError, IOError) as exc:
                self.release()
                raise WorkflowBusyError(f"Task is locked by another process: {self.lock_path}") from exc
        else:
            import fcntl
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, IOError) as exc:
                self.release()
                raise WorkflowBusyError(f"Task is locked by another process: {self.lock_path}") from exc

    def release(self) -> None:
        if self._file_obj is not None:
            if self._fd is not None:
                try:
                    if sys.platform == "win32":
                        import msvcrt
                        self._file_obj.seek(0)
                        try:
                            msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
                    else:
                        import fcntl
                        try:
                            fcntl.flock(self._fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                except Exception:
                    pass
            try:
                self._file_obj.close()
            except OSError:
                pass
            self._file_obj = None
            self._fd = None


def iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def compute_feedback_id(
    task_id: str,
    round_number: int,
    reviewed_sha: str,
    feedback_data: Dict[str, Any],
    raw_response_hash: str,
) -> str:
    """Binds a user decision to the exact task, round, reviewed SHA, and GPT feedback."""
    content = json.dumps(
        {
            "task_id": task_id,
            "round": round_number,
            "reviewed_head_sha": reviewed_sha,
            "data": feedback_data,
            "raw_response_hash": raw_response_hash,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return f"fb-{digest}"


def raw_response_digest(raw_response: str) -> str:
    return hashlib.sha256(raw_response.encode("utf-8")).hexdigest()


def get_git_head_sha(project_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=project_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()
    except Exception as exc:
        raise WorkflowError(f"Could not determine git HEAD SHA in {project_path}: {exc}") from exc


def is_managed_root_handoff_pointer(
    project_path: Optional[Path],
    rel_path: str,
    expected_task_id: Optional[str] = None,
) -> bool:
    """Verifies whether rel_path is the root HANDOFF.md managed pointer for the expected task."""
    norm = rel_path.strip().replace("\\", "/")
    if norm != "HANDOFF.md" or project_path is None:
        return False

    pointer_path = project_path / "HANDOFF.md"
    try:
        if pointer_path.is_symlink() or not pointer_path.is_file():
            return False
    except OSError:
        return False

    # If HANDOFF.md was tracked in HEAD, ensure the committed version was also a managed pointer
    try:
        head_proc = subprocess.run(
            ["git", "show", "HEAD:HANDOFF.md"],
            cwd=project_path,
            capture_output=True,
            text=True,
        )
        if head_proc.returncode == 0 and not head_proc.stdout.startswith(POINTER_MARKER):
            return False
    except Exception:
        return False

    task_id = (expected_task_id or "").strip()
    if not task_id:
        current_ptr = project_path / "handoffs" / ".current-task"
        try:
            if current_ptr.is_symlink() or not current_ptr.is_file():
                return False
            task_id = current_ptr.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return False

    if not task_id or "/" in task_id or "\\" in task_id or ".." in task_id:
        return False

    target_handoff = project_path / "handoffs" / task_id / "HANDOFF.md"
    try:
        if target_handoff.is_symlink() or not target_handoff.is_file():
            return False
        content = pointer_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeError):
        return False

    expected_pointer = (
        f"{POINTER_MARKER}\n# Active task handoff\n\n"
        f"Read [handoffs/{task_id}/HANDOFF.md](handoffs/{task_id}/HANDOFF.md) first.\n"
    )
    return content == expected_pointer


def is_workflow_internal_path(
    rel_path: str,
    project_path: Optional[Path] = None,
    expected_task_id: Optional[str] = None,
) -> bool:
    norm = rel_path.strip().replace("\\", "/")
    if norm.startswith("handoffs/") or norm == "handoffs":
        return True
    if norm.endswith(".workflow.lock") or norm == ".workflow.lock":
        return True
    if ".tmp." in norm or norm.endswith(".tmp"):
        return True
    if norm.startswith(".git/") or norm == ".git":
        return True
    if norm == "HANDOFF.md":
        return is_managed_root_handoff_pointer(project_path, norm, expected_task_id=expected_task_id)
    return False


def verify_source_identity(
    project_path: Path,
    expected_sha: str,
    expected_task_id: Optional[str] = None,
    allow_untracked: bool = False,
) -> None:
    """Verifies that current git HEAD equals expected_sha and working tree has no drift.

    All tracked modifications and untracked files are treated as source drift,
    excluding only internal workflow paths (handoffs/, .workflow.lock, *.tmp*, .git/,
    and a verified root HANDOFF.md managed pointer for the expected task).
    When allow_untracked=True (e.g. read-only first-round planning on a published remote SHA),
    untracked files are permitted, while modified tracked files and HEAD drift still fail closed.
    """
    current_head = get_git_head_sha(project_path)
    if current_head.strip().lower() != expected_sha.strip().lower():
        raise WorkflowError(
            f"BLOCKED_SOURCE_CHANGED: HEAD SHA drift detected. Expected '{expected_sha}', but current HEAD is '{current_head}'."
        )

    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=project_path,
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception as exc:
        raise WorkflowError(f"Failed to check git status in {project_path}: {exc}") from exc

    drifted: List[str] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            status_code = parts[0]
            fpath = parts[1]
            if " -> " in fpath:
                fpath = fpath.split(" -> ")[1]
            if allow_untracked and status_code == "??":
                continue
            if not is_workflow_internal_path(fpath, project_path=project_path, expected_task_id=expected_task_id):
                drifted.append(f"{parts[0]} {fpath}")

    if drifted:
        raise WorkflowError(
            f"BLOCKED_SOURCE_CHANGED: Working tree has {len(drifted)} uncommitted or untracked source file(s): "
            f"{', '.join(drifted[:5])}. All source files must match commit '{expected_sha}'."
        )


def check_working_tree_clean(project_path: Path) -> None:
    """Verifies that git working tree has no uncommitted modifications to tracked files."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=project_path,
            check=True,
            capture_output=True,
            text=True,
        )
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        modified_tracked = [l for l in lines if not l.startswith("??")]
        if modified_tracked:
            raise WorkflowError(
                f"Working tree has uncommitted modifications ({len(modified_tracked)} files: "
                f"{', '.join(modified_tracked[:3])}). "
                "Commit all changes before recording work or performing review exchange."
            )
    except subprocess.CalledProcessError as exc:
        raise WorkflowError(f"Failed to check git status in {project_path}: {exc}") from exc


def sanitize_and_normalize_repo_url(url: str) -> str:
    """Sanitizes repository URL, removing user credentials and converting git/ssh to https."""
    clean = url.strip()
    clean = re.sub(r"https?://[^/@]+@", "https://", clean)
    m = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", clean)
    if m:
        clean = f"https://{m.group(1)}/{m.group(2)}"
    elif clean.endswith(".git"):
        clean = clean[:-4]
    return clean.rstrip("/")


def detect_remote_repo_url(project_path: Path) -> Optional[str]:
    """Attempts to detect public/safe remote origin URL from git config."""
    try:
        proc = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=project_path,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return sanitize_and_normalize_repo_url(proc.stdout.strip())
    except Exception:
        pass
    return None


def _resolve_target_remote(
    project_path: Path,
    remote: Optional[str],
    expected_repo_url: Optional[str],
) -> Optional[str]:
    if remote:
        return remote
    if not expected_repo_url:
        return "origin"
    target_norm = sanitize_and_normalize_repo_url(expected_repo_url)
    proc = subprocess.run(
        ["git", "remote", "-v"],
        cwd=project_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        return None
    matches: List[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and sanitize_and_normalize_repo_url(parts[1]) == target_norm:
            if parts[0] not in matches:
                matches.append(parts[0])
    if not matches:
        return None
    return "origin" if "origin" in matches else matches[0]


def check_remote_publish_status(
    project_path: Path, sha: str, remote: Optional[str] = None,
    expected_repo_url: Optional[str] = None, allow_fetch: bool = True,
) -> str:
    """Return PUSHED / UNPUSHED / UNKNOWN using live target remote refs, never cached refs."""
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        return "UNKNOWN"
    try:
        target_remote = _resolve_target_remote(project_path, remote, expected_repo_url)
        if not target_remote:
            return "UNKNOWN"
        remote_result = subprocess.run(
            ["git", "remote", "get-url", target_remote], cwd=project_path,
            capture_output=True, text=True, timeout=10,
        )
        if remote_result.returncode != 0:
            return "UNKNOWN"
        if expected_repo_url and sanitize_and_normalize_repo_url(remote_result.stdout) != sanitize_and_normalize_repo_url(expected_repo_url):
            return "UNKNOWN"
        fresh = subprocess.run(
            ["git", "ls-remote", "--heads", target_remote], cwd=project_path,
            capture_output=True, text=True, timeout=20,
        )
        if fresh.returncode != 0:
            return "UNKNOWN"
        tips = [line.split()[0] for line in fresh.stdout.splitlines() if len(line.split()) == 2]
        if not tips:
            return "UNPUSHED"
        if sha.lower() in {tip.lower() for tip in tips}:
            return "PUSHED"
        if not allow_fetch:
            return "UNKNOWN"
        # Fetch only the named remote, pruning stale refs; this does not push or alter the worktree.
        update = subprocess.run(
            ["git", "fetch", "--no-tags", "--prune", target_remote], cwd=project_path,
            capture_output=True, text=True, timeout=90,
        )
        if update.returncode != 0:
            return "UNKNOWN"
        for tip in tips:
            check = subprocess.run(
                ["git", "merge-base", "--is-ancestor", sha, tip], cwd=project_path,
                capture_output=True, text=True, timeout=10,
            )
            if check.returncode == 0:
                return "PUSHED"
            if check.returncode not in (0, 1):
                return "UNKNOWN"
        return "UNPUSHED"
    except (OSError, subprocess.TimeoutExpired):
        return "UNKNOWN"


def check_commit_pushed(
    project_path: Path, sha: str, remote: Optional[str] = None,
    expected_repo_url: Optional[str] = None,
) -> bool:
    """Backward-compatible verified-only boolean; UNKNOWN is never treated as pushed."""
    return check_remote_publish_status(project_path, sha, remote, expected_repo_url) == "PUSHED"


def verify_commit_exists(project_path: Path, sha: str) -> str:
    sha = sha.strip()
    if not re.fullmatch(r"^[0-9a-fA-F]{40}$", sha):
        raise WorkflowError(f"Commit SHA must be a 40-character hexadecimal string: {sha}")
    try:
        subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=project_path,
            check=True,
            capture_output=True,
        )
        return sha
    except Exception as exc:
        raise WorkflowError(f"Commit SHA {sha} does not exist in git repository: {project_path}") from exc


def get_task_dir(project_path: Path, task_id: Optional[str] = None) -> Path:
    handoffs = project_path / "handoffs"
    if not handoffs.is_dir():
        raise WorkflowError(f"handoffs directory not found in {project_path}")
    if task_id:
        td = handoffs / task_id
        if not td.is_dir():
            raise WorkflowError(f"Task directory does not exist: {td}")
        return td
    current_ptr = handoffs / ".current-task"
    if not current_ptr.is_file():
        raise WorkflowError("No active task specified and handoffs/.current-task pointer is missing.")
    tid = current_ptr.read_text(encoding="utf-8").strip()
    td = handoffs / tid
    if not td.is_dir():
        raise WorkflowError(f"Active task pointer references missing directory: {td}")
    return td


def load_state(task_dir: Path) -> Dict[str, Any]:
    state_file = task_dir / "workflow.json"
    if not state_file.is_file():
        raise WorkflowError(f"workflow.json not found in {task_dir}")
    try:
        return json.loads(state_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise WorkflowError(f"Failed to read workflow.json in {task_dir}: {exc}") from exc


def save_state(task_dir: Path, state: Dict[str, Any]) -> None:
    """Saves workflow state using atomic temporary file replacement."""
    state["updated_at"] = iso_now()
    task_dir.mkdir(parents=True, exist_ok=True)
    temp_file = task_dir / f"workflow.tmp.{os.getpid()}.json"
    try:
        temp_file.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temp_file, task_dir / "workflow.json")
    finally:
        if temp_file.exists():
            try:
                temp_file.unlink()
            except OSError:
                pass


def update_chat_url(task_dir: Path, new_chat_url: str) -> None:
    if not validate_chatgpt_origin(new_chat_url):
        raise WorkflowError(f"Invalid ChatGPT origin URL: {new_chat_url}")
    state = load_state(task_dir)
    current_url = state.get("chat_url")
    if current_url and current_url != new_chat_url:
        prev_urls = state.setdefault("previous_chat_urls", [])
        if current_url not in prev_urls:
            prev_urls.append(current_url)
    state["chat_url"] = new_chat_url
    save_state(task_dir, state)


def validate_execution_timestamp(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkflowError("Test evidence requires a genuine executed_at timestamp with timezone.")
    stamp = value.strip()
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise WorkflowError("Invalid executed_at ISO 8601 timestamp.") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise WorkflowError("executed_at must include a timezone offset.")
    return stamp


def parse_and_validate_test_evidence(evidence_raw: str, expected_sha: str) -> Dict[str, Any]:
    """Validates structured test evidence. Rejects plain strings like 'PASS'."""
    text = evidence_raw.strip()
    if not text:
        raise WorkflowError("Test evidence is empty.")

    # Plain string rejection
    if text.upper() in ("PASS", "PASSED", "OK", "SUCCESS", "TRUE", "1", "YES"):
        raise WorkflowError(
            f"Plain string '{text}' is rejected as test evidence. "
            "Evidence must be structured with 'command', 'exit_code': 0, 'tested_sha', and 'executed_at'."
        )

    # Try parsing as JSON first
    parsed_json = None
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            parsed_json = data
    except Exception:
        pass

    if parsed_json:
        cmd = parsed_json.get("command") or parsed_json.get("cmd")
        exit_code = parsed_json.get("exit_code")
        tested_sha = parsed_json.get("tested_sha") or parsed_json.get("sha")
        executed_at = parsed_json.get("executed_at")

        if not cmd or not isinstance(cmd, str):
            raise WorkflowError("Structured test evidence JSON missing valid 'command' string.")
        if type(exit_code) is not int or exit_code != 0:
            raise WorkflowError(f"Test evidence exit_code must be 0 for passing tests (got: {exit_code}).")
        if not tested_sha or str(tested_sha).strip().lower() != expected_sha.strip().lower():
            raise WorkflowError(
                f"Test evidence tested_sha mismatch: expected '{expected_sha}', got '{tested_sha}'."
            )
        return {
            "command": cmd,
            "exit_code": 0,
            "tested_sha": expected_sha,
            "executed_at": validate_execution_timestamp(executed_at),
            "recorded_at": iso_now(),
            "raw_output": text,
            "evidence_hash": compute_hash(text),
        }

    # If not JSON, check for structured key-value lines in text/markdown
    cmd_match = re.search(r"(?:command|cmd)\s*[:=]\s*[`\"']?([^`\"'\n\r]+)", text, re.IGNORECASE)
    exit_match = re.search(r"exit_code\s*[:=]\s*(\d+)", text, re.IGNORECASE)
    sha_match = re.search(r"(?:tested_sha|commit|sha)\s*[:=]\s*[`\"']?([0-9a-fA-F]{40})", text, re.IGNORECASE)
    timestamp_match = re.search(r"^\s*executed_at\s*[:=]\s*[`\"']?([^`\"'\r\n]+)", text, re.IGNORECASE | re.MULTILINE)

    if cmd_match and exit_match and sha_match and timestamp_match:
        cmd = cmd_match.group(1).strip()
        ec = int(exit_match.group(1).strip())
        t_sha = sha_match.group(1).strip()

        if ec != 0:
            raise WorkflowError(f"Test evidence exit_code must be 0 for passing tests (got: {ec}).")
        if t_sha.lower() != expected_sha.lower():
            raise WorkflowError(
                f"Test evidence tested_sha mismatch: expected '{expected_sha}', got '{t_sha}'."
            )
        return {
            "command": cmd,
            "exit_code": 0,
            "tested_sha": expected_sha,
            "executed_at": validate_execution_timestamp(timestamp_match.group(1).strip()),
            "recorded_at": iso_now(),
            "raw_output": text,
            "evidence_hash": compute_hash(text),
        }

    raise WorkflowError(
        "Invalid test evidence: unstructured text is rejected. "
        "Test evidence must provide structured 'command', 'exit_code': 0, 'tested_sha' matching current HEAD, and timestamp."
    )


def parse_and_validate_review_response(
    response_text: str,
    expected_task_id: str,
    expected_round: int,
    expected_head_sha: str,
    expected_stage: str = STAGE_WAITING_REVIEW,
) -> Dict[str, Any]:
    """Extracts and strictly validates machine-readable JSON block from ChatGPT response.

    Fails closed if block is missing, ambiguous (>1 blocks), has malformed round or SHA mismatch,
    or decision is invalid for current stage.
    """
    if not response_text:
        return {"valid": False, "status": "BLOCKED_EMPTY_RESPONSE", "reason": "Empty response text from ChatGPT", "data": None}

    pattern = re.compile(
        r"```(?:json:chatgpt-review|json|chatgpt-review)?\s*(\{[\s\S]*?\})\s*```",
        re.MULTILINE,
    )
    raw_blocks = pattern.findall(response_text)
    candidate_blocks: List[Dict[str, Any]] = []

    for block in raw_blocks:
        try:
            data = json.loads(block)
            if isinstance(data, dict) and "task_id" in data and "decision" in data:
                candidate_blocks.append(data)
        except Exception:
            pass

    if len(candidate_blocks) == 0:
        # Fallback for DOM-extracted text where code blocks were stripped of markdown backticks
        raw_json_blocks = re.findall(r"(\{\s*\"task_id\"[\s\S]*?\n\})", response_text)
        for block in raw_json_blocks:
            try:
                data = json.loads(block)
                if isinstance(data, dict) and "task_id" in data and "decision" in data:
                    candidate_blocks.append(data)
            except Exception:
                pass

    if len(candidate_blocks) == 0:
        return {
            "valid": False,
            "status": "BLOCKED_NO_CONTRACT_BLOCK",
            "reason": "Missing machine-readable JSON block matching schema in ChatGPT response.",
            "data": None,
        }

    if len(candidate_blocks) > 1:
        return {
            "valid": False,
            "status": "BLOCKED_AMBIGUOUS_FEEDBACK",
            "reason": f"Ambiguous response: found {len(candidate_blocks)} conflicting contract JSON blocks in response.",
            "data": None,
        }

    data = candidate_blocks[0]

    # Validate task_id
    if data.get("task_id") != expected_task_id:
        return {
            "valid": False,
            "status": "BLOCKED_TASK_ID_MISMATCH",
            "reason": f"Task ID mismatch: expected '{expected_task_id}', got '{data.get('task_id')}'",
            "data": data,
        }

    # Safe validate round
    raw_round = data.get("round")
    if type(raw_round) is not int:
        return {
            "valid": False,
            "status": "BLOCKED_MALFORMED_ROUND",
            "reason": f"Invalid round format in JSON: expected integer {expected_round}, got {type(raw_round).__name__} ({raw_round!r})",
            "data": data,
        }

    parsed_round = raw_round
    if parsed_round != int(expected_round):
        return {
            "valid": False,
            "status": "BLOCKED_ROUND_MISMATCH",
            "reason": f"Round mismatch: expected {expected_round}, got {parsed_round}",
            "data": data,
        }

    # Validate reviewed_head_sha
    reviewed_sha = str(data.get("reviewed_head_sha") or "").strip().lower()
    expected_sha = str(expected_head_sha).strip().lower()
    if reviewed_sha != expected_sha:
        return {
            "valid": False,
            "status": "BLOCKED_SHA_MISMATCH",
            "reason": f"SHA mismatch: expected '{expected_sha}', got '{reviewed_sha}'",
            "data": data,
        }

    # Validate decision
    decision = data.get("decision")
    if decision not in VALID_DECISIONS:
        return {
            "valid": False,
            "status": "BLOCKED_INVALID_DECISION",
            "reason": f"Invalid decision '{decision}'. Must be one of {sorted(VALID_DECISIONS)}",
            "data": data,
        }

    # Validate stage-allowed decisions
    if expected_stage == STAGE_WAITING_PLAN:
        if decision not in (DECISION_PLAN_READY, DECISION_NEEDS_INPUT, DECISION_BLOCKED):
            return {
                "valid": False,
                "status": "BLOCKED_INVALID_STAGE_DECISION",
                "reason": f"Decision '{decision}' is not allowed during planning stage (allowed: PLAN_READY, NEEDS_INPUT, BLOCKED).",
                "data": data,
            }
    elif expected_stage == STAGE_WAITING_REVIEW:
        if decision not in (DECISION_ACCEPTED, DECISION_CHANGES_REQUESTED, DECISION_NEEDS_INPUT, DECISION_BLOCKED):
            return {
                "valid": False,
                "status": "BLOCKED_INVALID_STAGE_DECISION",
                "reason": f"Decision '{decision}' is not allowed during review stage (allowed: ACCEPTED, CHANGES_REQUESTED, NEEDS_INPUT, BLOCKED).",
                "data": data,
            }

    # Validate next_action
    next_action = data.get("next_action")
    if not isinstance(next_action, str) or not next_action.strip():
        return {
            "valid": False,
            "status": "BLOCKED_MISSING_NEXT_ACTION",
            "reason": "Missing or empty 'next_action' field in review feedback.",
            "data": data,
        }

    # Validate findings
    if "findings" not in data or not isinstance(data.get("findings"), list):
        return {
            "valid": False,
            "status": "BLOCKED_INVALID_FINDINGS",
            "reason": "'findings' must be present and must be a list.",
            "data": data,
        }

    findings = data["findings"]
    if decision == DECISION_CHANGES_REQUESTED:
        if len(findings) == 0:
            return {
                "valid": False,
                "status": "BLOCKED_EMPTY_FINDINGS",
                "reason": "Decision 'CHANGES_REQUESTED' requires a non-empty findings list.",
                "data": data,
            }

    for idx, item in enumerate(findings):
        if not isinstance(item, dict):
            return {
                "valid": False,
                "status": "BLOCKED_MALFORMED_FINDING",
                "reason": f"Finding at index {idx} must be a dictionary/object.",
                "data": data,
            }
        fid = item.get("id") or item.get("code")
        desc = item.get("description") or item.get("summary") or item.get("detail") or item.get("message")
        if not desc:
            title_val = item.get("title")
            if isinstance(title_val, str) and title_val.strip():
                desc = title_val.strip()
        if not desc:
            pattern = rf"{re.escape(fid)}(?:[ \t|]*P[0-3])?[ \t|]*([^\r\n|]+?)(?=(?:F-\d{{3}}|其中|机器可读|```|\r|\n|\Z))"
            m = re.search(pattern, response_text)
            if m and m.group(1).strip():
                desc = m.group(1).strip()
            elif item.get("evidence") and isinstance(item["evidence"], str):
                evidence_str = item["evidence"].strip()
                desc = (evidence_str.split("。")[0].strip() or evidence_str[:100]).strip()
        if not fid or not isinstance(fid, str) or not fid.strip():
            return {
                "valid": False,
                "status": "BLOCKED_MALFORMED_FINDING",
                "reason": f"Finding at index {idx} must have a non-empty 'id' or 'code' string.",
                "data": data,
            }
        if not desc or not isinstance(desc, str) or not desc.strip():
            return {
                "valid": False,
                "status": "BLOCKED_MALFORMED_FINDING",
                "reason": f"Finding '{fid}' must have a non-empty description.",
                "data": data,
            }
        item["id"] = fid
        item["description"] = desc

        # Check severity (support priority alias)
        raw_sev = item.get("severity") or item.get("priority")
        if not isinstance(raw_sev, str) or raw_sev.strip().upper() not in VALID_SEVERITIES:
            return {
                "valid": False,
                "status": "BLOCKED_MALFORMED_FINDING",
                "reason": f"Finding '{fid}' missing or invalid 'severity' (or 'priority'). Must be one of {sorted(VALID_SEVERITIES)}.",
                "data": data,
            }
        item["severity"] = raw_sev.strip().upper()

        # Check file
        file_val = item.get("file")
        if not isinstance(file_val, str) or not file_val.strip():
            return {
                "valid": False,
                "status": "BLOCKED_MALFORMED_FINDING",
                "reason": f"Finding '{fid}' missing or empty 'file'.",
                "data": data,
            }

        # Check line: in review stage (CHANGES_REQUESTED), strictly int >= 1; in PLAN_READY, optional
        line_val = item.get("line")
        if decision == DECISION_PLAN_READY:
            if "line" in item and item["line"] is not None:
                if type(item["line"]) is not int or item["line"] < 1:
                    return {
                        "valid": False,
                        "status": "BLOCKED_MALFORMED_FINDING",
                        "reason": f"Finding '{fid}' has invalid 'line' (must be an integer >= 1).",
                        "data": data,
                    }
        else:
            if type(line_val) is not int or line_val < 1:
                return {
                    "valid": False,
                    "status": "BLOCKED_MALFORMED_FINDING",
                    "reason": f"Finding '{fid}' missing or invalid 'line' (must be an integer >= 1).",
                    "data": data,
                }

        # Check evidence
        evidence_val = item.get("evidence")
        if not isinstance(evidence_val, str) or not evidence_val.strip():
            return {
                "valid": False,
                "status": "BLOCKED_MALFORMED_FINDING",
                "reason": f"Finding '{fid}' missing or empty 'evidence'.",
                "data": data,
            }

        # For blocking severities in review stage (CHANGES_REQUESTED), check fix_steps and regression_test
        if decision == DECISION_CHANGES_REQUESTED and item["severity"] in BLOCKING_SEVERITIES:
            fix_steps = item.get("fix_steps")
            if not isinstance(fix_steps, list) or len(fix_steps) == 0 or not all(isinstance(s, str) and s.strip() for s in fix_steps):
                return {
                    "valid": False,
                    "status": "BLOCKED_MALFORMED_FINDING",
                    "reason": f"Finding '{fid}' missing or invalid 'fix_steps' (must be a non-empty list of non-empty strings).",
                    "data": data,
                }
            reg_test = item.get("regression_test")
            if not isinstance(reg_test, str) or not reg_test.strip():
                return {
                    "valid": False,
                    "status": "BLOCKED_MALFORMED_FINDING",
                    "reason": f"Finding '{fid}' missing or empty 'regression_test'.",
                    "data": data,
                }

    if decision == DECISION_PLAN_READY:
        steps = data.get("steps")
        if not isinstance(steps, list) or len(steps) == 0 or not all(isinstance(s, str) and s.strip() for s in steps):
            return {
                "valid": False,
                "status": "BLOCKED_MALFORMED_PLAN",
                "reason": "Decision 'PLAN_READY' requires a non-empty list of non-empty 'steps'.",
                "data": data,
            }
        check_cmd = data.get("check")
        if not isinstance(check_cmd, str) or not check_cmd.strip():
            return {
                "valid": False,
                "status": "BLOCKED_MALFORMED_PLAN",
                "reason": "Decision 'PLAN_READY' requires a non-empty 'check' command string.",
                "data": data,
            }

    return {"valid": True, "status": "OK", "reason": "OK", "data": data}


def apply_review_decision(
    task_dir: Path,
    decision: str,
    findings: List[Any],
    reviewed_sha: str,
    next_action: str,
    is_simulated: bool = False,
    feedback_data: Optional[Dict[str, Any]] = None,
    data: Optional[Dict[str, Any]] = None,
    raw_response: Optional[str] = None,
    raw_log_path: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Persist verified GPT feedback and wait for an explicit user decision."""
    state = load_state(task_dir)
    root = project_root(task_dir.parent.parent)
    eff_stage_check = state.get("business_stage") or state.get("stage")
    commit_pushed = (state.get("commit_publish_status") == "PUSHED")
    allow_untracked = (eff_stage_check == STAGE_WAITING_PLAN and commit_pushed)
    verify_source_identity(root, reviewed_sha, expected_task_id=state.get("task_id") or task_dir.name, allow_untracked=allow_untracked)
    eff_stage = state.get("business_stage") or state.get("stage")
    if eff_stage == STAGE_WAITING_PLAN:
        if decision not in (DECISION_PLAN_READY, DECISION_NEEDS_INPUT, DECISION_BLOCKED):
            raise WorkflowError(
                f"Decision '{decision}' is not allowed during planning stage (allowed: PLAN_READY, NEEDS_INPUT, BLOCKED)."
            )
    elif eff_stage in (STAGE_WAITING_REVIEW, STAGE_WAITING_FIX_OR_DIAGNOSIS):
        if decision not in (DECISION_ACCEPTED, DECISION_CHANGES_REQUESTED, DECISION_NEEDS_INPUT, DECISION_BLOCKED):
            raise WorkflowError(
                f"Decision '{decision}' is not allowed during review stage (allowed: ACCEPTED, CHANGES_REQUESTED, NEEDS_INPUT, BLOCKED)."
            )
    else:
        raise WorkflowError(f"Cannot apply review decision during stage '{eff_stage}'.")

    if is_simulated:
        state["is_simulated_test"] = True

    fb_data = feedback_data if isinstance(feedback_data, dict) else data
    if not isinstance(fb_data, dict):
        fb_data = kwargs.get("feedback_data") or kwargs.get("data")
    if not isinstance(fb_data, dict):
        fb_data = {
            "task_id": state.get("task_id") or task_dir.name,
            "decision": decision,
            "findings": findings,
            "reviewed_head_sha": reviewed_sha,
            "next_action": next_action,
        }

    active_tx = state.get("active_transaction")
    raw_round = active_tx.get("round") if isinstance(active_tx, dict) else fb_data.get("round")
    if type(raw_round) is not int:
        raw_round = state.get("planning_attempt", 1) if eff_stage == STAGE_WAITING_PLAN else state.get("round", 1)
    round_number = raw_round
    task_id = str(state.get("task_id") or task_dir.name)
    fb_data.setdefault("task_id", task_id)
    fb_data.setdefault("round", round_number)
    fb_data.setdefault("reviewed_head_sha", reviewed_sha)
    fb_data.setdefault("decision", decision)
    fb_data.setdefault("findings", findings)
    fb_data.setdefault("next_action", next_action)
    raw_response_text = raw_response or ""
    response_hash = raw_response_digest(raw_response_text)
    response_path = raw_log_path or (
        f"logs/round-{round_number}-{active_tx.get('kind', 'review') if isinstance(active_tx, dict) else 'review'}-chatgpt.txt"
        if raw_response is not None
        else None
    )
    feedback_id = compute_feedback_id(task_id, round_number, reviewed_sha, fb_data, response_hash)
    full_findings = fb_data.get("findings")
    if not isinstance(full_findings, list):
        full_findings = list(findings)
    state["last_feedback"] = {
        "task_id": task_id,
        "round": round_number,
        "origin_stage": eff_stage,
        "decision": decision,
        "findings": full_findings,
        "reviewed_head_sha": reviewed_sha,
        "next_action": next_action,
        "data": fb_data,
        "raw_log_path": response_path,
        "raw_response_hash": response_hash,
        "feedback_id": feedback_id,
        "timestamp": iso_now(),
    }
    state["stage"] = STAGE_WAITING_USER_DECISION
    state["business_stage"] = eff_stage
    state["blocked_from_stage"] = None
    state["next_action"] = f"GPT feedback saved. Run workflow decide --feedback-id {feedback_id} to choose the next step."
    save_state(task_dir, state)
    return state


def has_current_user_continue(state: Dict[str, Any]) -> bool:
    feedback = state.get("last_feedback")
    decision = state.get("last_user_decision")
    return (
        isinstance(feedback, dict)
        and isinstance(decision, dict)
        and decision.get("decision") == "CONTINUE"
        and decision.get("task_id") == state.get("task_id")
        and decision.get("feedback_id") == feedback.get("feedback_id")
        and decision.get("round") == feedback.get("round")
        and decision.get("reviewed_head_sha") == feedback.get("reviewed_head_sha")
    )


def retire_completed_transaction(state: Dict[str, Any]) -> None:
    active_tx = state.get("active_transaction")
    if not isinstance(active_tx, dict) or active_tx.get("applied") is not True:
        return
    completed = state.setdefault("completed_transactions", [])
    if not any(item.get("request_id") == active_tx.get("request_id") for item in completed if isinstance(item, dict)):
        completed.append(active_tx)
    state["active_transaction"] = None


def _migrate_legacy_feedback(state: Dict[str, Any], task_dir: Path) -> bool:
    """Move old automatic-advance feedback states behind the explicit decision gate."""
    legacy_stages = {
        STAGE_WAITING_EXECUTION,
        STAGE_WAITING_FIX_OR_DIAGNOSIS,
        STAGE_WAITING_ACCEPTANCE_DONE,
        STAGE_PAUSED_LIMIT_EXCEEDED,
        STAGE_SIMULATED_TEST_PASSED,
    }
    if state.get("stage") not in legacy_stages:
        return False

    old_feedback = state.get("last_feedback")
    if not isinstance(old_feedback, dict) or not old_feedback.get("decision"):
        origin = state.get("business_stage") or state.get("stage")
        state["stage"] = STAGE_BLOCKED
        state["business_stage"] = origin
        state["blocked_from_stage"] = origin
        state["next_action"] = (
            "Legacy task has no saved GPT feedback to review. It is blocked until its feedback can be recovered."
        )
        return True
    if old_feedback.get("feedback_id"):
        return False

    task_id = str(state.get("task_id") or task_dir.name)
    tx = state.get("active_transaction")
    tx_round = tx.get("round") if isinstance(tx, dict) else None
    raw_round = old_feedback.get("round", tx_round)
    if type(raw_round) is not int:
        raw_round = state.get("round", 1)
        if raw_round < 1:
            raw_round = 1
    round_number = raw_round

    decision = str(old_feedback.get("decision"))
    stage = state.get("stage")
    origin = old_feedback.get("origin_stage") or old_feedback.get("source_stage")
    if origin not in (STAGE_WAITING_PLAN, STAGE_WAITING_REVIEW, STAGE_WAITING_FIX_OR_DIAGNOSIS):
        origin = STAGE_WAITING_PLAN if decision == DECISION_PLAN_READY or stage == STAGE_WAITING_EXECUTION else STAGE_WAITING_REVIEW

    reviewed_sha = str(old_feedback.get("reviewed_head_sha") or state.get("head_sha") or "")
    kind = "plan" if origin == STAGE_WAITING_PLAN else "review"
    raw_log_path = f"logs/round-{round_number}-{kind}-chatgpt.txt"
    raw_file = task_dir / raw_log_path
    if not raw_file.is_file():
        legacy_file = task_dir / f"logs/round-{round_number}-chatgpt.txt"
        if legacy_file.is_file():
            raw_log_path = f"logs/round-{round_number}-chatgpt.txt"
            raw_file = legacy_file
    raw_response = raw_file.read_text(encoding="utf-8") if raw_file.is_file() else ""

    feedback_data = old_feedback.get("data")
    if raw_response:
        parsed = parse_and_validate_review_response(
            raw_response,
            expected_task_id=task_id,
            expected_round=round_number,
            expected_head_sha=reviewed_sha,
            expected_stage=STAGE_WAITING_PLAN if origin == STAGE_WAITING_PLAN else STAGE_WAITING_REVIEW,
        )
        raw_data = parsed.get("data")
        if (
            isinstance(raw_data, dict)
            and raw_data.get("task_id") == task_id
            and raw_data.get("round") == round_number
            and str(raw_data.get("reviewed_head_sha") or "").lower() == reviewed_sha.lower()
            and raw_data.get("decision") == decision
        ):
            feedback_data = raw_data
    if not isinstance(feedback_data, dict):
        feedback_data = {
            key: value
            for key, value in old_feedback.items()
            if key not in ("timestamp", "feedback_id", "raw_log_path", "raw_response_hash")
        }
        feedback_data.update({
            "task_id": task_id,
            "round": round_number,
            "reviewed_head_sha": reviewed_sha,
            "decision": decision,
            "findings": old_feedback.get("findings", []),
            "next_action": old_feedback.get("next_action", "Legacy GPT feedback"),
        })
        if decision == DECISION_PLAN_READY:
            feedback_data.setdefault("steps", state.get("plan_steps", []))
            feedback_data.setdefault("check", state.get("plan_check", ""))

    if decision not in VALID_DECISIONS:
        state["stage"] = STAGE_BLOCKED
        state["business_stage"] = origin
        state["blocked_from_stage"] = origin
        state["next_action"] = "Legacy feedback has an unsupported decision and cannot be continued automatically."
        return True

    feedback_data = dict(feedback_data)
    feedback_data.setdefault("task_id", task_id)
    feedback_data.setdefault("round", round_number)
    feedback_data.setdefault("reviewed_head_sha", reviewed_sha)
    feedback_data.setdefault("decision", decision)
    feedback_data.setdefault("findings", old_feedback.get("findings", []))
    feedback_data.setdefault("next_action", old_feedback.get("next_action", "Legacy GPT feedback"))
    full_findings = feedback_data.get("findings")
    if not isinstance(full_findings, list):
        full_findings = list(old_feedback.get("findings", []))
        feedback_data["findings"] = full_findings
    response_hash = raw_response_digest(raw_response)
    feedback_id = compute_feedback_id(task_id, round_number, reviewed_sha, feedback_data, response_hash)
    state["last_feedback"] = {
        **old_feedback,
        "task_id": task_id,
        "round": round_number,
        "origin_stage": origin,
        "reviewed_head_sha": reviewed_sha,
        "findings": full_findings,
        "data": feedback_data,
        "raw_log_path": raw_log_path if raw_file.is_file() else None,
        "raw_response_hash": response_hash,
        "feedback_id": feedback_id,
    }
    state["stage"] = STAGE_WAITING_USER_DECISION
    state["business_stage"] = origin
    state["blocked_from_stage"] = None
    state["next_action"] = f"Legacy GPT feedback awaits user decision. Run workflow decide --feedback-id {feedback_id}."
    return True


def decide_user_feedback(
    project: Path,
    feedback_id: str,
    decision: str,
    instructions: Optional[str],
    task_id: Optional[str] = None,
    finding_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Records a user-provided decision tied to the current complete GPT feedback."""
    root = project_root(project)
    task_dir = get_task_dir(root, task_id)

    with TaskLock(task_dir):
        state = load_state(task_dir)
        if state.get("stage") != STAGE_WAITING_USER_DECISION:
            raise WorkflowError(
                f"Cannot decide during stage '{state.get('stage')}'; current feedback is not waiting for a user decision."
            )

        decision_value = str(decision or "").strip().upper()
        if decision_value not in VALID_USER_DECISIONS:
            raise WorkflowError(f"Invalid user decision '{decision}'. Must be one of {sorted(VALID_USER_DECISIONS)}.")
        user_instructions = instructions if isinstance(instructions, str) else ""
        if decision_value == "CONTINUE" and not user_instructions.strip():
            raise WorkflowError("CONTINUE requires non-empty user instructions.")

        feedback = state.get("last_feedback")
        if not isinstance(feedback, dict):
            raise WorkflowError("No complete GPT feedback is available for this task.")
        task_id_value = str(state.get("task_id") or task_dir.name)
        data = feedback.get("data")
        if not isinstance(data, dict):
            raise WorkflowError("Current feedback is incomplete; resume the task to migrate legacy feedback first.")

        try:
            feedback_round = int(feedback.get("round"))
        except (TypeError, ValueError):
            raise WorkflowError("Current feedback has no valid round binding.")
        origin_stage = feedback.get("origin_stage")
        current_round = state.get("planning_attempt", 1) if origin_stage == STAGE_WAITING_PLAN else state.get("round", 1)
        if feedback_round != current_round:
            raise WorkflowError(
                f"Stale feedback round: feedback is round {feedback_round}, but current round is {current_round}."
            )

        reviewed_sha = str(feedback.get("reviewed_head_sha") or "")
        if not reviewed_sha or reviewed_sha.lower() != str(state.get("head_sha") or "").lower():
            raise WorkflowError("Stale feedback: reviewed SHA does not match the task's current head SHA.")
        if feedback.get("task_id") != task_id_value:
            raise WorkflowError("Stale feedback: task ID does not match the current task.")
        if origin_stage != (state.get("business_stage") or origin_stage):
            raise WorkflowError("Stale feedback: origin stage does not match the current task stage.")
        if data.get("task_id") != task_id_value or data.get("round") != feedback_round:
            raise WorkflowError("Stale feedback: contract task ID or round does not match the saved feedback.")
        if str(data.get("reviewed_head_sha") or "").lower() != reviewed_sha.lower():
            raise WorkflowError("Stale feedback: contract SHA does not match the saved feedback.")
        if data.get("decision") != feedback.get("decision"):
            raise WorkflowError("Stale feedback: contract decision does not match the saved feedback.")

        active_tx = state.get("active_transaction")
        if active_tx is not None:
            validate_transaction_structure(active_tx, task_id_value)
            expected_kind = "plan" if origin_stage == STAGE_WAITING_PLAN else "review"
            if (
                active_tx.get("round") != feedback_round
                or str(active_tx.get("head_sha") or "").lower() != reviewed_sha.lower()
                or active_tx.get("kind") != expected_kind
                or active_tx.get("delivery_status") != "CONFIRMED_USER_TURN"
            ):
                raise WorkflowError("Stale feedback: active exchange transaction does not match the saved feedback.")
            active_tx["applied"] = True

        raw_log_path = feedback.get("raw_log_path")
        raw_response_hash = str(feedback.get("raw_response_hash") or "")
        if raw_log_path:
            kind = "plan" if origin_stage == STAGE_WAITING_PLAN else "review"
            expected_path = f"logs/round-{feedback_round}-{kind}-chatgpt.txt"
            legacy_path = f"logs/round-{feedback_round}-chatgpt.txt"
            if raw_log_path == legacy_path:
                expected_path = legacy_path
            if raw_log_path != expected_path:
                raise WorkflowError("Stale feedback: raw response log path does not match the feedback round.")
            raw_file = task_dir / expected_path
            try:
                current_raw_hash = raw_response_digest(raw_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeError) as exc:
                raise WorkflowError(f"Current feedback raw response log is unavailable: {exc}") from exc
            if current_raw_hash != raw_response_hash:
                raise WorkflowError("Stale feedback: raw response log content has changed.")
        elif raw_response_hash != raw_response_digest(""):
            raise WorkflowError("Stale feedback: raw response log is missing.")

        expected_feedback_id = compute_feedback_id(
            task_id_value,
            feedback_round,
            reviewed_sha,
            data,
            raw_response_hash,
        )
        if feedback.get("feedback_id") != expected_feedback_id or feedback_id != expected_feedback_id:
            raise WorkflowError("Feedback ID is stale or does not match the current complete GPT feedback.")

        findings = data.get("findings")
        if not isinstance(findings, list) or findings != feedback.get("findings"):
            raise WorkflowError("Current feedback findings are incomplete or have changed.")
        selected_ids = list(finding_ids or [])
        if any(not isinstance(fid, str) or not fid.strip() for fid in selected_ids):
            raise WorkflowError("Finding IDs must be non-empty strings.")
        if len(selected_ids) != len(set(selected_ids)):
            raise WorkflowError("A finding ID may be selected only once.")
        available_ids = {item.get("id") for item in findings if isinstance(item, dict)}
        unknown_ids = [fid for fid in selected_ids if fid not in available_ids]
        if unknown_ids:
            raise WorkflowError(f"Finding ID(s) do not belong to current feedback: {', '.join(unknown_ids)}.")

        eff_stage_decide = state.get("business_stage") or state.get("stage")
        commit_pushed = (state.get("commit_publish_status") == "PUSHED")
        allow_untracked = (eff_stage_decide == STAGE_WAITING_PLAN and commit_pushed)
        verify_source_identity(root, reviewed_sha, expected_task_id=task_id_value, allow_untracked=allow_untracked)
        selected_findings = [item for item in findings if isinstance(item, dict) and item.get("id") in selected_ids]
        user_decision = {
            "task_id": task_id_value,
            "round": feedback_round,
            "reviewed_head_sha": reviewed_sha,
            "feedback_id": expected_feedback_id,
            "decision": decision_value,
            "instructions": user_instructions,
            "selected_finding_ids": selected_ids,
            "selected_findings": selected_findings,
            "recorded_via": "workflow decide CLI",
            "timestamp": iso_now(),
        }
        state.setdefault("user_decisions", []).append(user_decision)
        state["last_user_decision"] = user_decision
        state["selected_findings"] = selected_findings

        if decision_value == "FINISH":
            state["stage"] = STAGE_USER_FINISHED
            state["business_stage"] = STAGE_USER_FINISHED
            state["next_action"] = "User marked this task finished; saved GPT feedback does not represent a GPT acceptance."
        elif decision_value == "ABORT":
            state["stage"] = STAGE_ABORTED
            state["business_stage"] = STAGE_ABORTED
            state["next_action"] = "Task stopped by a user decision."
        elif origin_stage == STAGE_WAITING_PLAN:
            if feedback.get("decision") in (DECISION_NEEDS_INPUT, DECISION_BLOCKED):
                retire_completed_transaction(state)
                state["planning_attempt"] = feedback_round + 1
                state["stage"] = STAGE_WAITING_PLAN
                state["business_stage"] = STAGE_WAITING_PLAN
                state["next_action"] = "User supplied planning context. Run workflow exchange to request the next plan response."
            else:
                steps = data.get("steps")
                check_cmd = data.get("check")
                if not isinstance(steps, list) or not steps or not all(isinstance(step, str) and step.strip() for step in steps):
                    raise WorkflowError("Cannot continue a plan without the complete PLAN_READY steps.")
                if not isinstance(check_cmd, str) or not check_cmd.strip():
                    raise WorkflowError("Cannot continue a plan without the complete PLAN_READY check command.")
                state["plan_steps"] = steps
                state["plan_check"] = check_cmd
                state["stage"] = STAGE_WAITING_EXECUTION
                state["business_stage"] = STAGE_WAITING_EXECUTION
                state["next_action"] = "User authorized the saved plan. Implement it, run checks, and record the work."
        else:
            state["findings_history"] = selected_findings
            state["last_reviewed_sha"] = reviewed_sha
            if feedback.get("decision") in (DECISION_NEEDS_INPUT, DECISION_BLOCKED):
                retire_completed_transaction(state)
                state["round"] = feedback_round + 1
                state["stage"] = STAGE_WAITING_REVIEW
                state["business_stage"] = STAGE_WAITING_REVIEW
                state["next_action"] = "User supplied review context. Run workflow exchange to request a new GPT review response."
            else:
                state["stage"] = STAGE_WAITING_FIX_OR_DIAGNOSIS
                state["business_stage"] = STAGE_WAITING_FIX_OR_DIAGNOSIS
                state["next_action"] = "User authorized only the selected findings and instructions. Implement that scope, run checks, and record the work."

        state["blocked_from_stage"] = None
        save_state(task_dir, state)
        return state


def start_workflow(
    project: Path,
    title: str,
    task_id: Optional[str] = None,
    slug: Optional[str] = None,
    chat_url: Optional[str] = None,
    model: Optional[str] = None,
    thinking_mode: Optional[str] = None,
    repo_url: Optional[str] = None,
    pr_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Initializes task files and persistent workflow state bound to current git HEAD."""
    if chat_url and not validate_conversation_url(chat_url):
        raise WorkflowError(f"Invalid ChatGPT conversation URL: {chat_url}")
    root = project_root(project)
    head_sha = get_git_head_sha(root)

    ns = argparse.Namespace(
        project=str(root),
        title=title,
        task_id=task_id,
        slug=slug,
    )
    start_task(ns)

    task_dir = get_task_dir(root, task_id)
    actual_task_id = task_dir.name

    safe_repo_url = sanitize_and_normalize_repo_url(repo_url) if repo_url else detect_remote_repo_url(root)
    safe_pr_url = pr_url.strip() if pr_url else None
    publish_status = check_remote_publish_status(root, head_sha, expected_repo_url=safe_repo_url)
    commit_pushed = publish_status == "PUSHED"

    with TaskLock(task_dir):
        state: Dict[str, Any] = {
            "task_id": actual_task_id,
            "title": title,
            "round": 0,
            "planning_attempt": 1,
            "stage": STAGE_WAITING_PLAN,
            "business_stage": STAGE_WAITING_PLAN,
            "blocked_from_stage": None,
            "head_sha": head_sha,
            "repo_url": safe_repo_url,
            "pr_url": safe_pr_url,
            "commit_publish_status": publish_status,
            "chat_url": chat_url,
            "previous_chat_urls": [],
            "model": model,
            "thinking_mode": thinking_mode,
            "active_transaction": None,
            "next_action": "Run workflow exchange to request initial task plan from ChatGPT.",
            "findings_history": [],
            "tracked_findings": {},
            "consecutive_no_improvement": 0,
            "is_diagnosis": False,
            "total_repair_rounds": 0,
            "test_evidence_recorded": False,
            "last_test_evidence": None,
            "last_feedback": None,
            "continuation_brief": None,
            "created_at": iso_now(),
            "updated_at": iso_now(),
        }
        save_state(task_dir, state)
        return state


def is_recoverable_source_drift_block(state: Dict[str, Any]) -> bool:
    """Returns True only when the task is BLOCKED specifically due to BLOCKED_SOURCE_CHANGED
    from an active pre-acceptance work/review business stage."""
    if state.get("stage") != STAGE_BLOCKED:
        return False
    b_stage = state.get("business_stage")
    blocked_from = state.get("blocked_from_stage") or b_stage
    allowed_stages = (
        STAGE_WAITING_EXECUTION,
        STAGE_WAITING_FIX_OR_DIAGNOSIS,
        STAGE_WAITING_REVIEW,
    )
    if b_stage not in allowed_stages or blocked_from not in allowed_stages:
        return False
    reason = str(state.get("next_action") or "").strip()
    return reason.startswith("BLOCKED_SOURCE_CHANGED:")


VALID_DELIVERY_STATUSES = {
    "SEND_ATTEMPTED",
    "SENT_UNCONFIRMED",
    "DELIVERY_UNKNOWN",
    "CONFIRMED_USER_TURN",
    "NOT_SENT",
}


def validate_transaction_structure(
    active_tx: Any,
    expected_task_id: str,
) -> Dict[str, Any]:
    """Validates transaction internal structure, types, hashes, and consistency fail-closed.

    Independent of current Git HEAD or round exchange expectations, ensuring that any
    active or historical transaction in state is structurally valid before any
    operations (including controlled invalidation) can inspect or alter it.
    """
    if not isinstance(active_tx, dict):
        raise DeliveryError("Malformed active_transaction: must be a JSON object/dict.")

    if "applied" not in active_tx or type(active_tx["applied"]) is not bool:
        raise DeliveryError(
            "Malformed active_transaction: missing or invalid 'applied' field (must be a strict boolean)."
        )
    is_applied = active_tx["applied"]

    required_str_fields = ("request_id", "kind", "head_sha", "message", "message_hash", "delivery_status")
    for field in required_str_fields:
        val = active_tx.get(field)
        if not isinstance(val, str) or not val.strip():
            raise DeliveryError(
                f"Malformed active_transaction: missing or invalid required string field '{field}'."
            )

    tx_kind = active_tx["kind"].strip()
    if tx_kind not in ("plan", "review"):
        raise DeliveryError(
            f"Malformed active_transaction: invalid 'kind' '{tx_kind}' (must be 'plan' or 'review')."
        )

    tx_head_sha = active_tx["head_sha"].strip().lower()
    if not re.fullmatch(r"^[0-9a-f]{40}$", tx_head_sha):
        raise DeliveryError(
            f"Malformed active_transaction: 'head_sha' must be a 40-character hex SHA (got '{active_tx['head_sha']}')."
        )

    raw_round = active_tx.get("round")
    if type(raw_round) is not int:
        raise DeliveryError(
            f"Malformed active_transaction: 'round' must be a strict integer (got {type(raw_round).__name__}: {raw_round!r})."
        )
    tx_round = raw_round
    if tx_round < 1:
        raise DeliveryError(f"Malformed active_transaction: 'round' must be >= 1 (got {tx_round}).")

    delivery_status = active_tx["delivery_status"].strip()
    if delivery_status not in VALID_DELIVERY_STATUSES:
        raise DeliveryError(
            f"Malformed active_transaction: invalid delivery_status '{delivery_status}'."
        )

    tx_req_id = active_tx["request_id"].strip()
    expected_tx_req_id = f"req-{expected_task_id}-r{tx_round}-{tx_kind}"
    if tx_req_id != expected_tx_req_id:
        raise DeliveryError(
            f"Transaction request_id conflict: active_transaction has '{tx_req_id}', "
            f"expected '{expected_tx_req_id}'."
        )

    computed_hash = compute_hash(active_tx["message"]).lower()
    recorded_hash = active_tx["message_hash"].strip().lower()
    if computed_hash != recorded_hash:
        raise DeliveryError(
            f"Transaction content collision for request '{tx_req_id}': "
            f"recorded message_hash '{recorded_hash}' does not match message content hash '{computed_hash}'."
        )

    if is_applied:
        if delivery_status != "CONFIRMED_USER_TURN":
            raise DeliveryError(
                f"Malformed active_transaction: applied=True requires delivery_status 'CONFIRMED_USER_TURN' "
                f"(got '{delivery_status}')."
            )

    return active_tx


def _invalidate_stale_transaction(
    state: Dict[str, Any],
    reason: str,
    superseded_by_sha: str,
) -> Optional[str]:
    """Invalidates an existing active_transaction when superseded by source drift, preserving audit trail."""
    active_tx = state.get("active_transaction")
    if active_tx is None:
        return None
    task_id = str(state.get("task_id") or "")
    validate_transaction_structure(active_tx, task_id)

    if active_tx["applied"] is True:
        return None

    tx_sha = str(active_tx.get("head_sha") or "").strip().lower()
    sup_sha = str(superseded_by_sha or "").strip().lower()
    if tx_sha and sup_sha and tx_sha != sup_sha:
        req_id = str(active_tx.get("request_id") or "")
        invalidated_entry = {
            **active_tx,
            "invalidated_at": iso_now(),
            "invalidated_reason": reason,
            "superseded_by_head_sha": superseded_by_sha,
        }
        state.setdefault("invalidated_transactions", []).append(invalidated_entry)
        state["active_transaction"] = None
        return req_id
    return None


def record_work(
    project: Path,
    task_id: Optional[str] = None,
    head_sha: Optional[str] = None,
    test_evidence: Optional[str] = None,
    summary: Optional[str] = None,
) -> Dict[str, Any]:
    """Records real commit SHA and structured test evidence; advances stage to WAITING_REVIEW."""
    root = project_root(project)
    task_dir = get_task_dir(root, task_id)

    with TaskLock(task_dir):
        state = load_state(task_dir)
        eff_stage = state.get("business_stage") or state.get("stage")

        if state.get("stage") == STAGE_WAITING_USER_DECISION:
            feedback_id = (state.get("last_feedback") or {}).get("feedback_id", "<id>")
            raise WorkflowError(f"GPT feedback is waiting for a user decision. Run workflow decide --feedback-id {feedback_id}.")
        if state.get("stage") in (STAGE_USER_FINISHED, STAGE_ABORTED):
            raise WorkflowError(f"Task is terminal at stage '{state.get('stage')}'.")

        # Fail-closed transaction integrity validation on any active_transaction in state
        task_id_for_tx = str(state.get("task_id") or task_dir.name)
        active_tx = state.get("active_transaction")
        if active_tx is not None:
            validate_transaction_structure(active_tx, task_id_for_tx)

        if state.get("stage") == STAGE_PAUSED_LIMIT_EXCEEDED or eff_stage == STAGE_PAUSED_LIMIT_EXCEEDED:
            raise WorkflowError(
                "Legacy repair-limit state must be migrated by workflow resume before work can continue."
            )
        if state.get("stage") == STAGE_WAITING_ACCEPTANCE_DONE or eff_stage == STAGE_WAITING_ACCEPTANCE_DONE:
            raise WorkflowError("Task has already been ACCEPTED. Cannot record further work.")

        is_drift_recovery = is_recoverable_source_drift_block(state)
        if state.get("stage") == STAGE_BLOCKED:
            if not is_drift_recovery:
                raise WorkflowError(
                    f"Cannot record work during stage '{eff_stage}'. "
                    "Task is BLOCKED for a non-source-drift reason or non-recoverable stage."
                )
        elif eff_stage not in (STAGE_WAITING_EXECUTION, STAGE_WAITING_FIX_OR_DIAGNOSIS):
            raise WorkflowError(
                f"Cannot record work during stage '{eff_stage}'. "
                "Work can only be recorded when business stage is WAITING_EXECUTION or WAITING_FIX_OR_DIAGNOSIS."
            )

        if not has_current_user_continue(state):
            raise WorkflowError("Cannot record work without a CONTINUE decision for the current GPT feedback.")

        previous_head_sha = str(state.get("head_sha") or "").strip()
        block_reason_before = str(state.get("next_action") or "").strip()

        current_head = get_git_head_sha(root)
        if head_sha:
            if head_sha.strip().lower() != current_head.lower():
                raise WorkflowError(
                    f"Specified head_sha '{head_sha}' does not match current git HEAD '{current_head}'."
                )

        verified_sha = verify_commit_exists(root, current_head)

        if is_drift_recovery and eff_stage == STAGE_WAITING_REVIEW:
            if verified_sha.lower() == previous_head_sha.lower():
                raise WorkflowError(
                    f"Cannot recover source-drift blocked review using previously recorded stale head_sha '{verified_sha}'. "
                    "Commit the new changes and record work with the new HEAD SHA."
                )

        # Source identity verification: HEAD must equal commit and no uncommitted/untracked drift
        verify_source_identity(root, verified_sha, expected_task_id=state.get("task_id") or task_dir.name)

        evidence_arg = (test_evidence or "").strip()
        if not evidence_arg:
            raise WorkflowError("Test evidence must be specified.")

        evidence_file = Path(evidence_arg)
        if not evidence_file.is_file():
            evidence_file = root / evidence_arg
        if not evidence_file.is_file():
            raise WorkflowError(
                f"Test evidence must be an existing readable file containing structured test evidence (got raw string or non-existent path: '{evidence_arg}')."
            )

        evidence_content = evidence_file.read_text(encoding="utf-8").strip()
        parsed_ev = parse_and_validate_test_evidence(evidence_content, verified_sha)
        parsed_ev["summary"] = summary or "Implementation work"
        parsed_ev["file_path"] = str(evidence_file)
        parsed_ev["file_hash"] = compute_hash(evidence_content)

        invalidated_req_id: Optional[str] = None
        if is_drift_recovery or (
            isinstance(state.get("active_transaction"), dict)
            and state["active_transaction"].get("applied") is False
        ):
            invalidated_req_id = _invalidate_stale_transaction(
                state=state,
                reason=(
                    f"Superseded by new commit '{verified_sha}' during record_work "
                    f"(previous head_sha '{previous_head_sha}')."
                ),
                superseded_by_sha=verified_sha,
            )

        if is_drift_recovery:
            state.setdefault("drift_recovery_history", []).append(
                {
                    "recovered_at": iso_now(),
                    "blocked_from_stage": state.get("blocked_from_stage") or eff_stage,
                    "blocked_reason": block_reason_before,
                    "previous_head_sha": previous_head_sha,
                    "new_head_sha": verified_sha,
                    "previous_round": state.get("round", 0),
                    "new_round": state.get("round", 0) + 1,
                    "invalidated_request_id": invalidated_req_id,
                    "evidence_hash": parsed_ev["file_hash"],
                }
            )

        # Append to TEST_RESULTS.md in task_dir
        test_results_path = task_dir / "TEST_RESULTS.md"
        recovery_line = (
            f"- Recovery Mode: `SOURCE_DRIFT_RECOVERY` (previous SHA: `{previous_head_sha}`, "
            f"invalidated tx: `{invalidated_req_id or 'none'}`)\n"
            if is_drift_recovery
            else ""
        )
        entry = (
            f"\n\n## Work Record - {iso_now()}\n"
            f"- Commit SHA: `{verified_sha}`\n"
            f"{recovery_line}"
            f"- Evidence File: `{evidence_file}`\n"
            f"- Command: `{parsed_ev['command']}`\n"
            f"- Exit Code: `{parsed_ev['exit_code']}`\n"
            f"- Executed At: `{parsed_ev['executed_at']}`\n"
            f"- Evidence Hash: `{parsed_ev['file_hash']}`\n"
            f"- Summary: {summary or 'Implementation work'}\n"
            f"- Test Evidence Content:\n```\n{evidence_content}\n```\n"
        )
        with test_results_path.open("a", encoding="utf-8") as f:
            f.write(entry)

        # Update state
        state["head_sha"] = verified_sha
        state["test_evidence_recorded"] = True
        state["last_test_evidence"] = parsed_ev
        state["stage"] = STAGE_WAITING_REVIEW
        state["business_stage"] = STAGE_WAITING_REVIEW
        state["blocked_from_stage"] = None
        state["commit_publish_status"] = check_remote_publish_status(root, verified_sha, expected_repo_url=state.get("repo_url"))
        state["round"] = state.get("round", 0) + 1
        retire_completed_transaction(state)
        state["next_action"] = "Run workflow exchange to send review request to ChatGPT."
        save_state(task_dir, state)
        return state


def build_plan_request_message(
    state: Dict[str, Any], task_dir: Path, request_id: str, project_path: Path
) -> str:
    task_id = state["task_id"]
    head_sha = state["head_sha"]
    title = state.get("title", task_id)

    brief_file = task_dir / "TASK_BRIEF.md"
    if not brief_file.is_file():
        raise WorkflowError(f"Required review material 'TASK_BRIEF.md' is missing in {task_dir}.")
    task_brief = brief_file.read_text(encoding="utf-8").strip()
    if not task_brief:
        raise WorkflowError(f"Required review material 'TASK_BRIEF.md' is empty in {task_dir}.")

    repo_posix = project_path.resolve().as_posix()
    repo_url = state.get("repo_url")
    pr_url = state.get("pr_url")
    commit_pushed = (state.get("commit_publish_status") == "PUSHED")

    commit_url = f"{repo_url}/commit/{head_sha}" if repo_url else "Not configured (BLOCKED_MATERIALS)"
    tree_url = f"{repo_url}/tree/{head_sha}" if repo_url else "Not configured (BLOCKED_MATERIALS)"
    pr_link = pr_url if pr_url else "Not configured"
    remote_status = "PUSHED_TO_REMOTE" if commit_pushed else "UNPUSHED / PENDING_PUBLISH (Commit exists locally only)"
    remote_brief_path = f"handoffs/{task_id}/TASK_BRIEF.md"

    try:
        git_log = subprocess.run(
            ["git", "log", "-n", "3", "--oneline"],
            cwd=project_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except Exception:
        git_log = f"{head_sha[:8]} Baseline commit"

    continuation_section = ""
    if state.get("continuation_brief"):
        continuation_section = f"\n## Continuation Context\n{state['continuation_brief']}\n"

    user_decision_section = ""
    prior_decision = state.get("last_user_decision")
    if isinstance(prior_decision, dict) and prior_decision.get("decision") == "CONTINUE":
        user_decision_section = (
            "\n## User Instructions for This Planning Attempt\n"
            f"{prior_decision.get('instructions', '')}\n"
            f"Selected finding IDs: {', '.join(prior_decision.get('selected_finding_ids', [])) or 'None'}\n"
            "Do not treat unselected or omitted findings as accepted.\n"
        )

    findings_section = ""
    history = state.get("findings_history", [])
    if history:
        items = "\n".join(f"- `{f.get('id', 'F-?')}`: {f.get('description', '')}" for f in history if isinstance(f, dict))
        findings_section = f"\n## Previous User-Selected Findings\n{items}\n"

    plan_round = state.get("planning_attempt", 1)

    return f"""# Antigravity Task Plan Request [{request_id}]

- **Task ID**: `{task_id}`
        - **Round**: {plan_round} (Planning)
- **Input Baseline Commit SHA**: `{head_sha}`
- **Repository Root (Local Context)**: `{repo_posix}`
- **Task Title**: {title}

## Readable Materials & Remote Entry Points
- **Exact Commit URL**: {commit_url}
- **Source Tree at Commit**: {tree_url}
- **Pull Request URL**: {pr_link}
- **Commit Publish Status**: {remote_status}
- **Task Brief Remote Path**: `{remote_brief_path}`

## Task Brief & Requirements
{task_brief}
{continuation_section}{findings_section}{user_decision_section}
## Planning Instructions
请务必实际访问并阅读上述精确 SHA (`{head_sha}`) 的代码及改动。
注意：本次规划与审查仅覆盖指定 SHA 代码，本地可能存在的未跟踪文件或差异不包含在内。
若因未推送或网络无法读取指定 SHA 代码，必须直接返回 decision 为 BLOCKED 或 NEEDS_INPUT，严禁在未读取真实源码的情况下直接判定。
你负责设计：steps 必须写到执行端无需再读代码判断的程度（文件、函数、具体改动；容易写错的地方给代码片段）。每个 P0/P1 修复都要配一个在旧代码上会失败的测试。执行端只照 steps 做，有疑问会回 NEEDS_INPUT。
请在回复末尾附带严格符合下述契约的机器可读 JSON 区块：

```json:chatgpt-review
{{
  "task_id": "{task_id}",
  "round": {plan_round},
  "reviewed_head_sha": "{head_sha}",
  "decision": "<PLAN_READY | NEEDS_INPUT | BLOCKED>",
  "steps": [
    "1. 文件 → 函数 → 具体改动",
    "..."
  ],
  "check": "完整测试命令",
  "findings": [],
  "next_action": "实施计划说明"
}}
```
"""


def build_review_request_message(
    state: Dict[str, Any], task_dir: Path, request_id: str, project_path: Path
) -> str:
    task_id = state["task_id"]
    head_sha = state["head_sha"]
    rnd = state.get("round", 1)
    is_diag = state.get("is_diagnosis", False)
    diag_flag = " (DIAGNOSIS MODE)" if is_diag else ""

    brief_file = task_dir / "TASK_BRIEF.md"
    if not brief_file.is_file():
        raise WorkflowError(f"Required review material 'TASK_BRIEF.md' is missing in {task_dir}.")
    task_brief = brief_file.read_text(encoding="utf-8").strip()
    if not task_brief:
        raise WorkflowError(f"Required review material 'TASK_BRIEF.md' is empty in {task_dir}.")

    repo_posix = project_path.resolve().as_posix()
    repo_url = state.get("repo_url")
    pr_url = state.get("pr_url")
    commit_pushed = (state.get("commit_publish_status") == "PUSHED")

    commit_url = f"{repo_url}/commit/{head_sha}" if repo_url else "Not configured (BLOCKED_MATERIALS)"
    tree_url = f"{repo_url}/tree/{head_sha}" if repo_url else "Not configured (BLOCKED_MATERIALS)"
    pr_link = pr_url if pr_url else "Not configured"
    remote_status = "PUSHED_TO_REMOTE" if commit_pushed else "UNPUSHED / PENDING_PUBLISH (Commit exists locally only)"
    remote_brief_path = f"handoffs/{task_id}/TASK_BRIEF.md"
    remote_test_results_path = f"handoffs/{task_id}/TEST_RESULTS.md"

    try:
        git_log = subprocess.run(
            ["git", "log", "-n", "5", "--oneline"],
            cwd=project_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except Exception:
        git_log = f"{head_sha[:8]} Reviewed commit"

    try:
        git_diff = subprocess.run(
            ["git", "diff", "--stat", f"{head_sha}~1", head_sha],
            cwd=project_path,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except Exception:
        git_diff = "Diff stat not available"

    last_evidence = state.get("last_test_evidence")
    if isinstance(last_evidence, dict):
        evidence_str = (
            f"- Command: `{last_evidence.get('command')}`\n"
            f"- Exit Code: `{last_evidence.get('exit_code')}`\n"
            f"- Tested Commit: `{last_evidence.get('tested_sha')}`\n"
            f"- Execution Timestamp: `{last_evidence.get('executed_at')}`\n"
            f"- Evidence File: `{last_evidence.get('file_path', 'structured')}`\n"
            f"- Evidence Hash: `{last_evidence.get('file_hash', last_evidence.get('evidence_hash'))}`\n"
            f"```\n{last_evidence.get('raw_output', '')}\n```"
        )
    else:
        evidence_str = str(last_evidence or "No structured test evidence recorded.")

    continuation_section = ""
    if state.get("continuation_brief"):
        continuation_section = f"\n## Continuation Context\n{state['continuation_brief']}\n"

    findings_section = ""
    history = state.get("findings_history", [])
    if history:
        items = "\n".join(f"- `{f.get('id', 'F-?')}`: {f.get('description', '')}" for f in history if isinstance(f, dict))
        findings_section = f"\n## Previous Unresolved Findings (Please explicitly re-verify each)\n{items}\n"

    user_decision_section = ""
    prior_decision = state.get("last_user_decision")
    if isinstance(prior_decision, dict) and prior_decision.get("decision") == "CONTINUE":
        user_decision_section = (
            "\n## User Instructions for This Review Round\n"
            f"{prior_decision.get('instructions', '')}\n"
            f"Selected finding IDs: {', '.join(prior_decision.get('selected_finding_ids', [])) or 'None'}\n"
            "Only selected findings are in the authorized implementation scope. Unselected findings remain unaccepted.\n"
        )

    rereview_section = ""
    last_reviewed = state.get("last_reviewed_sha")
    if last_reviewed:
        rereview_section = f"""## 复审范围
本轮为复审，只审 `{last_reviewed}..{head_sha}` 的改动：逐条确认用户选择的 findings 是否已修复；新问题均应报告并按实际严重程度分类。finding 的等级和用户未选择的状态都不能表示已接受。

"""

    return f"""# Antigravity Code Review Request [{request_id}]{diag_flag}

- **Task ID**: `{task_id}`
- **Round**: {rnd}
- **Reviewed Head Commit SHA**: `{head_sha}`
- **Repository Root (Local Context)**: `{repo_posix}`

## Readable Materials & Remote Entry Points
- **Exact Commit URL**: {commit_url}
- **Source Tree at Commit**: {tree_url}
- **Pull Request URL**: {pr_link}
- **Commit Publish Status**: {remote_status}
- **Task Brief Remote Path**: `{remote_brief_path}`
- **Test Evidence Remote Path**: `{remote_test_results_path}`

## Task Brief & Acceptance Scope
{task_brief}

## Recent Git Commits
```
{git_log}
```

## Diff Stat for Reviewed Commit (Metadata Only)
```
{git_diff}
```

## Verified Test Evidence
{evidence_str}
{continuation_section}{findings_section}{user_decision_section}{rereview_section}## Review Instructions
请针对上述精确 SHA (`{head_sha}`) 的实际源码与已验证测试证据进行严格、独立的审查（注意：Diff Stat 仅为摘要，不能替代真实代码）。
注意：本次审查仅覆盖指定 SHA 及其关联测试证据，本地未跟踪差异不包含在内。
若因未推送或网络无法读取指定 SHA 代码，必须直接返回 decision 为 BLOCKED 或 NEEDS_INPUT，严禁在未读取真实源码的情况下直接给出 ACCEPTED。
按实际影响为每条 finding 标记 P0/P1/P2/P3。不得假设任何等级会被自动接受或延后；用户会在完整反馈中选择下一步。
每条 finding 必须附能证实它的代码行，证实不了就不要报。
P0/P1 必须给出执行端可直接照做的 fix_steps。
请在回复末尾附带严格符合下述契约的机器可读 JSON 区块（注意：禁止使用默认 ACCEPTED，请根据真实审查结论判定）：

```json:chatgpt-review
{{
  "task_id": "{task_id}",
  "round": {rnd},
  "reviewed_head_sha": "{head_sha}",
  "decision": "<ACCEPTED | CHANGES_REQUESTED | NEEDS_INPUT | BLOCKED>",
  "findings": [
    // 若 decision 为 CHANGES_REQUESTED，必须提供非空列表：
    {{"id": "F-001", "severity": "P1", "description": "问题简述", "file": "路径", "line": 1, "evidence": "证实问题的那一行代码", "fix_steps": ["文件 → 函数 → 具体改动"], "regression_test": "测试名与断言", "introduced_by_fix": false}}
  ],
  "next_action": "下一步动作说明"
}}
```
"""


def validate_active_transaction(
    active_tx: Any,
    expected_task_id: str,
    expected_req_id: str,
    expected_kind: str,
    expected_round: int,
    expected_head_sha: str,
) -> Dict[str, Any]:
    """Validates any existing active_transaction fail-closed for structure, types, hash, and stage consistency."""
    validate_transaction_structure(active_tx, expected_task_id)

    is_applied = active_tx["applied"]
    tx_kind = active_tx["kind"].strip()
    tx_head_sha = active_tx["head_sha"].strip().lower()
    tx_round = active_tx["round"]
    tx_req_id = active_tx["request_id"].strip()
    delivery_status = active_tx["delivery_status"].strip()

    if not is_applied:
        if tx_kind != expected_kind:
            raise DeliveryError(
                f"Transaction kind conflict: active_transaction has kind '{tx_kind}', "
                f"expected '{expected_kind}'."
            )
        if tx_round != expected_round:
            raise DeliveryError(
                f"Transaction round conflict: active_transaction has round {tx_round}, "
                f"expected {expected_round}."
            )
        if tx_req_id != expected_req_id:
            raise DeliveryError(
                f"Transaction request_id conflict: active_transaction has '{tx_req_id}', "
                f"expected '{expected_req_id}'."
            )
        if tx_head_sha != str(expected_head_sha).strip().lower():
            raise DeliveryError(
                f"Transaction head_sha conflict: active_transaction has '{active_tx['head_sha']}', "
                f"expected '{expected_head_sha}'."
            )
    else:
        valid_prior_plan = (tx_kind == "plan" and tx_round == 1 and expected_kind == "review" and expected_round >= 1)
        valid_prior_review = (tx_kind == "review" and expected_kind == "review" and tx_round < expected_round)
        if not (valid_prior_plan or valid_prior_review):
            raise DeliveryError(
                f"Transaction state conflict: applied active_transaction '{tx_req_id}' "
                f"cannot precede or replace current request '{expected_req_id}'."
            )

    return active_tx


def execute_exchange(
    task_dir: Path,
    chat_url: Optional[str] = None,
    target_tab_id: Optional[str] = None,
    timeout: int = 180,
    expected_model: Optional[str] = None,
    expected_thinking: Optional[str] = None,
    dry_run: bool = False,
    _test_transport_response: Optional[str] = None,
) -> Dict[str, Any]:
    """Prepares and executes a formal round exchange with ChatGPT under task file lock."""
    with TaskLock(task_dir):
        pending_switch = False
        state = load_state(task_dir)
        if chat_url and not validate_conversation_url(chat_url):
            raise WorkflowError(f"Invalid ChatGPT conversation URL: {chat_url}")
        stage = state.get("stage")
        root = project_root(task_dir.parent.parent)

        # Fail-closed transaction integrity validation on any active_transaction in state
        task_id = str(state.get("task_id") or task_dir.name)
        active_tx = state.get("active_transaction")
        if active_tx is not None:
            validate_transaction_structure(active_tx, task_id)

        if stage == STAGE_WAITING_USER_DECISION:
            feedback_id = (state.get("last_feedback") or {}).get("feedback_id")
            return {
                "status": "BLOCKED",
                "reason": f"GPT feedback is waiting for a user decision. Run workflow decide --feedback-id {feedback_id or '<id>'}.",
                "feedback_id": feedback_id,
            }
        if stage in (STAGE_USER_FINISHED, STAGE_ABORTED):
            return {"status": "BLOCKED", "reason": f"Task is terminal at stage '{stage}'."}
        effective_stage = stage
        if stage == STAGE_BLOCKED:
            effective_stage = state.get("business_stage") or state.get("blocked_from_stage") or stage
        if effective_stage in (STAGE_WAITING_REVIEW, STAGE_WAITING_FIX_OR_DIAGNOSIS) and not has_current_user_continue(state):
            return {"status": "BLOCKED", "reason": "A CONTINUE decision for the current GPT feedback is required before another review exchange."}
        if stage == STAGE_WAITING_ACCEPTANCE_DONE:
            return {"status": "BLOCKED", "reason": "Legacy acceptance state requires workflow resume migration and a user decision."}
        if stage == STAGE_PAUSED_LIMIT_EXCEEDED:
            return {"status": "BLOCKED", "reason": "Legacy repair-limit state requires workflow resume migration and a user decision."}

        # Source identity verification at exchange entry point
        state["commit_publish_status"] = check_remote_publish_status(
            root,
            state.get("head_sha", ""),
            remote=state.get("remote"),
            expected_repo_url=state.get("repo_url"),
            allow_fetch=not dry_run,
        )
        is_plan_stage = (effective_stage == STAGE_WAITING_PLAN)
        commit_pushed = (state.get("commit_publish_status") == "PUSHED")
        allow_untracked = is_plan_stage and commit_pushed
        try:
            verify_source_identity(root, state["head_sha"], expected_task_id=state.get("task_id") or task_dir.name, allow_untracked=allow_untracked)
        except WorkflowError as exc:
            if not dry_run:
                current_head_now = ""
                try:
                    current_head_now = get_git_head_sha(root)
                except WorkflowError:
                    pass
                if current_head_now and current_head_now.strip().lower() != str(state.get("head_sha") or "").strip().lower():
                    _invalidate_stale_transaction(
                        state=state,
                        reason=str(exc),
                        superseded_by_sha=current_head_now,
                    )
                state["stage"] = STAGE_BLOCKED
                state["blocked_from_stage"] = state.get("business_stage")
                state["next_action"] = str(exc)
                save_state(task_dir, state)
            return {"status": "BLOCKED", "reason": str(exc)}

        if stage == STAGE_WAITING_EXECUTION:
            return {
                "status": "BLOCKED",
                "reason": "User-authorized work has not been recorded yet. Implement changes, verify tests, and run record-work first.",
            }
        if stage == STAGE_WAITING_FIX_OR_DIAGNOSIS:
            return {
                "status": "BLOCKED",
                "reason": "User-authorized work has not been recorded yet. Implement the selected scope, verify tests, and run record-work first.",
            }

        raw_state_round = state.get("round", 1)
        if stage == STAGE_WAITING_PLAN:
            expected_kind = "plan"
            expected_round = state.get("planning_attempt", 1)
            if type(expected_round) is not int or expected_round < 1:
                raise DeliveryError(f"Malformed workflow state: 'planning_attempt' must be a positive integer (got {expected_round!r}).")
        elif stage in (STAGE_WAITING_REVIEW, STAGE_WAITING_FIX_OR_DIAGNOSIS):
            expected_kind = "review"
            if isinstance(raw_state_round, bool) or not isinstance(raw_state_round, int) or raw_state_round < 1:
                raise DeliveryError(f"Malformed workflow state: 'round' must be a positive integer (got {raw_state_round!r}).")
            expected_round = raw_state_round
        elif stage == STAGE_BLOCKED:
            b_stage = state.get("business_stage") or state.get("blocked_from_stage") or STAGE_WAITING_PLAN
            if b_stage == STAGE_WAITING_PLAN:
                expected_kind = "plan"
                expected_round = state.get("planning_attempt", 1)
                if type(expected_round) is not int or expected_round < 1:
                    raise DeliveryError(f"Malformed workflow state: 'planning_attempt' must be a positive integer (got {expected_round!r}).")
            elif b_stage in (STAGE_WAITING_REVIEW, STAGE_WAITING_FIX_OR_DIAGNOSIS):
                expected_kind = "review"
                if isinstance(raw_state_round, bool) or not isinstance(raw_state_round, int) or raw_state_round < 1:
                    raise DeliveryError(f"Malformed workflow state: 'round' must be a positive integer (got {raw_state_round!r}).")
                expected_round = raw_state_round
            else:
                return {"status": "BLOCKED", "reason": f"Unknown or invalid workflow stage: {b_stage}"}
        else:
            return {"status": "BLOCKED", "reason": f"Unknown or invalid workflow stage: {stage}"}

        expected_req_id = f"req-{state['task_id']}-r{expected_round}-{expected_kind}"
        expected_head_sha = state["head_sha"]

        active_tx = state.get("active_transaction")
        if active_tx is not None:
            validate_active_transaction(
                active_tx=active_tx,
                expected_task_id=state["task_id"],
                expected_req_id=expected_req_id,
                expected_kind=expected_kind,
                expected_round=expected_round,
                expected_head_sha=expected_head_sha,
            )

        if active_tx is not None and active_tx["applied"] is False:
            # Resumption from existing validated unapplied transaction: take all fields from transaction
            is_recovery = True
            req_id = active_tx["request_id"]
            expected_round = active_tx["round"]
            req_kind = active_tx["kind"]
            expected_head_sha = active_tx["head_sha"]
            message = active_tx["message"]
            req_hash = active_tx["message_hash"]
            tx_chat_url = active_tx.get("chat_url")
            if chat_url and tx_chat_url and chat_url != tx_chat_url:
                if active_tx.get("delivery_status") == "NOT_SENT":
                    pending_switch = True
                    target_chat_url = chat_url
                    target_tab_id = target_tab_id
                else:
                    raise WorkflowError(
                        f"Cannot switch chat URL for transaction '{req_id}': transaction chat_url is '{tx_chat_url}', "
                        f"requested new chat_url is '{chat_url}'. Message may have been delivered to previous chat; refusing to switch."
                    )
            else:
                target_chat_url = active_tx.get("chat_url") or chat_url or state.get("chat_url")
                target_tab_id = active_tx.get("tab_id") or target_tab_id
            req_model = active_tx.get("model") or expected_model or state.get("model")
            req_thinking = active_tx.get("thinking_mode") or expected_thinking or state.get("thinking_mode")
        else:
            is_recovery = False
            req_kind = expected_kind
            req_id = expected_req_id
            if req_kind == "plan":
                message = build_plan_request_message(state, task_dir, req_id, root)
            else:
                message = build_review_request_message(state, task_dir, req_id, root)
            req_hash = compute_hash(message)
            target_chat_url = chat_url or state.get("chat_url")
            req_model = expected_model or state.get("model")
            req_thinking = expected_thinking or state.get("thinking_mode")

        if dry_run:
            return {
                "status": "DRY_RUN",
                "request_id": req_id,
                "request_hash": req_hash,
                "head_sha": expected_head_sha,
                "model": req_model,
                "thinking_mode": req_thinking,
                "message": message,
            }

        # Check readable materials entry point before formal sending
        has_readable_materials = bool(state.get("repo_url") or state.get("pr_url"))
        if not has_readable_materials and _test_transport_response is None:
            state["stage"] = STAGE_BLOCKED
            state["blocked_from_stage"] = state.get("business_stage")
            err_msg = (
                "BLOCKED_MATERIALS: No public/safe remote repository URL (--repo-url) or PR URL (--pr-url) configured. "
                "ChatGPT cannot read local paths. Provide a readable material entry point to proceed."
            )
            state["next_action"] = err_msg
            save_state(task_dir, state)
            return {"status": "BLOCKED", "reason": err_msg}

        relay = None
        if _test_transport_response is None:
            try:
                relay = BrowserRelay()
            except BrowserRelayError as exc:
                err_msg = f"BLOCKED_NO_BROWSER: {exc}"
                state["stage"] = STAGE_BLOCKED
                state["blocked_from_stage"] = state.get("business_stage")
                state["next_action"] = err_msg
                save_state(task_dir, state)
                return {"status": "BLOCKED", "reason": err_msg}

        if not is_recovery:
            if chat_url:
                update_chat_url(task_dir, chat_url)
                state = load_state(task_dir)

            target_chat_url = state.get("chat_url")
            active_tx = {
                "request_id": req_id,
                "kind": req_kind,
                "round": expected_round,
                "head_sha": expected_head_sha,
                "message": message,
                "message_hash": req_hash,
                "chat_url": target_chat_url,
                "tab_id": target_tab_id,
                "model": req_model,
                "thinking_mode": req_thinking,
                "delivery_status": "SEND_ATTEMPTED",
                "created_at": iso_now(),
                "applied": False,
            }
            state["active_transaction"] = active_tx
            save_state(task_dir, state)
        elif pending_switch:
            update_chat_url(task_dir, chat_url)
            state = load_state(task_dir)
            active_tx = state["active_transaction"]
            active_tx["chat_url"] = chat_url
            active_tx["tab_id"] = target_tab_id
            save_state(task_dir, state)
        elif chat_url and not active_tx.get("chat_url"):
            update_chat_url(task_dir, chat_url)
            state = load_state(task_dir)
            active_tx = state.get("active_transaction") or active_tx
            target_chat_url = active_tx.get("chat_url") or state.get("chat_url")

        # Save request markdown to logs
        logs_dir = task_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        req_file = logs_dir / f"round-{expected_round}-{req_kind}-request.md"
        req_file.write_text(message, encoding="utf-8")
        (logs_dir / f"round-{expected_round}-request.md").write_text(message, encoding="utf-8")

        # Determine skip_send: unknown delivery recovery queries DOM without re-sending
        skip_send = False
        if is_recovery:
            if active_tx.get("delivery_status") != "NOT_SENT":
                skip_send = True
            else:
                active_tx["delivery_status"] = "SEND_ATTEMPTED"
                save_state(task_dir, state)
        else:
            active_tx["delivery_status"] = "SEND_ATTEMPTED"
            save_state(task_dir, state)

        # On delivery confirmed callback (persists /c/id immediately before wait_for_response)
        def on_delivery_confirmed_cb(dinfo: Dict[str, Any]) -> None:
            cur_st = load_state(task_dir)
            cur_tx = cur_st.get("active_transaction") or {}
            cur_tx["delivery_status"] = "CONFIRMED_USER_TURN"
            if dinfo.get("chat_url"):
                cur_tx["chat_url"] = dinfo["chat_url"]
                if validate_chatgpt_origin(dinfo["chat_url"]):
                    cur_st["chat_url"] = dinfo["chat_url"]
            if dinfo.get("model"):
                cur_tx["model"] = dinfo["model"]
                cur_st["model"] = dinfo["model"]
            if dinfo.get("thinking_mode"):
                cur_tx["thinking_mode"] = dinfo["thinking_mode"]
                cur_st["thinking_mode"] = dinfo["thinking_mode"]
            cur_st["active_transaction"] = cur_tx
            save_state(task_dir, cur_st)

        # Transport execution
        if _test_transport_response is not None:
            raw_response = _test_transport_response
            state["is_simulated_test"] = True
            active_tx["delivery_status"] = "CONFIRMED_USER_TURN"
            save_state(task_dir, state)
        else:
            res = relay.run_e2e_review(
                task_id=state["task_id"],
                message=message,
                request_id=req_id,
                target_tab_id=target_tab_id,
                target_url_prefix=target_chat_url,
                timeout_secs=timeout,
                expected_model=req_model,
                expected_thinking=req_thinking,
                skip_send=skip_send,
                is_recovery=is_recovery,
                on_delivery_confirmed=on_delivery_confirmed_cb,
            )

            # Re-read state after callback may have updated it
            state = load_state(task_dir)
            active_tx = state.get("active_transaction") or active_tx

            if res.get("chat_url"):
                update_chat_url(task_dir, res["chat_url"])
                state = load_state(task_dir)
                active_tx = state.get("active_transaction") or active_tx

            if res.get("status") != "SUCCESS":
                if active_tx.get("delivery_status") != "CONFIRMED_USER_TURN":
                    if res.get("send_clicked") is False and not skip_send:
                        active_tx["delivery_status"] = "NOT_SENT"
                    else:
                        active_tx["delivery_status"] = "DELIVERY_UNKNOWN"
                state["stage"] = STAGE_BLOCKED
                state["blocked_from_stage"] = state.get("business_stage")
                if res.get("status") == "GENERATING":
                    err_msg = res.get("error") or "ChatGPT is still generating (reasoning in progress)."
                    state["next_action"] = "ChatGPT is still generating (reasoning in progress). Re-run workflow exchange to continue waiting for response."
                else:
                    err_msg = res.get("error") or res.get("status") or "Browser exchange failed"
                    state["next_action"] = f"Address browser exchange failure: {err_msg}"
                save_state(task_dir, state)
                return {"status": "BLOCKED", "error": err_msg, "journal": res}

            active_tx["delivery_status"] = "CONFIRMED_USER_TURN"
            if res.get("verified_model") and not state.get("model"):
                state["model"] = res["verified_model"]
                active_tx["model"] = res["verified_model"]
            if res.get("verified_thinking") and not state.get("thinking_mode"):
                state["thinking_mode"] = res["verified_thinking"]
                active_tx["thinking_mode"] = res["verified_thinking"]

            save_state(task_dir, state)
            raw_response = res.get("response_text", "")

        # Save raw response to logs
        resp_file = logs_dir / f"round-{expected_round}-{req_kind}-chatgpt.txt"
        raw_bytes = raw_response.encode("utf-8")
        resp_tmp = resp_file.with_suffix(".tmp")
        resp_tmp.write_bytes(raw_bytes)
        os.replace(resp_tmp, resp_file)
        (logs_dir / f"round-{expected_round}-chatgpt.txt").write_bytes(raw_bytes)
        if active_tx.get("delivery_status") != "CONFIRMED_USER_TURN":
            raise WorkflowError("Cannot persist authoritative response without confirmed delivery")
        active_tx["raw_response_path"] = f"logs/round-{expected_round}-{req_kind}-chatgpt.txt"
        active_tx["raw_response_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        state["active_transaction"] = active_tx
        save_state(task_dir, state)

        # Parse and validate response
        eff_parse_stage = (
            (state.get("business_stage") or state.get("blocked_from_stage") or stage)
            if stage == STAGE_BLOCKED
            else stage
        )
        parsed = parse_and_validate_review_response(
            response_text=raw_response,
            expected_task_id=state["task_id"],
            expected_round=expected_round,
            expected_head_sha=state["head_sha"],
            expected_stage=eff_parse_stage,
        )

        if not parsed["valid"]:
            state["stage"] = STAGE_BLOCKED
            state["blocked_from_stage"] = state.get("business_stage")
            state["next_action"] = f"Response rejected: {parsed['reason']}"
            save_state(task_dir, state)
            return {
                "status": "BLOCKED",
                "reason": parsed["reason"],
                "raw_response": raw_response,
            }

        pdata = parsed["data"]
        # Apply decision (ensure idempotency: do not re-apply already applied round)
        if active_tx.get("applied"):
            return {
                "status": "SUCCESS",
                "decision": pdata["decision"],
                "stage": state["stage"],
                "data": pdata,
            }

        updated_state = apply_review_decision(
            task_dir=task_dir,
            decision=pdata["decision"],
            findings=pdata.get("findings", []),
            reviewed_sha=state["head_sha"],
            next_action=pdata.get("next_action", ""),
            is_simulated=(_test_transport_response is not None),
            feedback_data=pdata,
            raw_response=raw_response,
            raw_log_path=f"logs/round-{expected_round}-{req_kind}-chatgpt.txt",
        )
        updated_state["active_transaction"]["applied"] = True
        save_state(task_dir, updated_state)

        return {
            "status": "SUCCESS",
            "decision": pdata["decision"],
            "stage": updated_state["stage"],
            "data": pdata,
            "feedback_id": updated_state["last_feedback"]["feedback_id"],
        }


def resume_workflow(
    project: Path,
    task_id: Optional[str] = None,
    chat_url: Optional[str] = None,
) -> str:
    """Resumes task workflow, supporting cross-chat continuation with history context."""
    root = project_root(project)
    task_dir = get_task_dir(root, task_id)

    with TaskLock(task_dir):
        state = load_state(task_dir)
        if _migrate_legacy_feedback(state, task_dir):
            save_state(task_dir, state)

        if chat_url and chat_url != state.get("chat_url"):
            if not validate_conversation_url(chat_url):
                raise WorkflowError(f"Invalid ChatGPT conversation URL: {chat_url}")
            update_chat_url(task_dir, chat_url)
            state = load_state(task_dir)

        brief_file = task_dir / "TASK_BRIEF.md"
        brief_text = brief_file.read_text(encoding="utf-8").strip() if brief_file.is_file() else "No brief"

        history = state.get("findings_history", [])
        findings_str = "\n".join(f"  - [{f.get('id')}]: {f.get('description')}" for f in history if isinstance(f, dict)) or "  None"
        feedback = state.get("last_feedback") or {}
        feedback_summary = {
            "feedback_id": feedback.get("feedback_id"),
            "decision": feedback.get("decision"),
            "round": feedback.get("round"),
            "reviewed_head_sha": feedback.get("reviewed_head_sha"),
        }
        user_decision = state.get("last_user_decision") or {}

        continuation = (
            f"# Continuation Brief for Task {state['task_id']}\n"
            f"- Title / Goal: {state.get('title')}\n"
            f"- Stage: {state.get('stage')}\n"
            f"- Round: {state.get('round')}\n"
            f"- Fixed Commit SHA: {state.get('head_sha')}\n"
            f"- Active Chat URL: {state.get('chat_url') or 'Not set'}\n"
            f"- Previous Chat URLs: {', '.join(state.get('previous_chat_urls', [])) or 'None'}\n"
            f"- Diagnosis Mode: {state.get('is_diagnosis', False)}\n"
            f"- Feedback ID: {feedback.get('feedback_id') or 'None'}\n"
            f"- Last Feedback Summary: {json.dumps(feedback_summary, ensure_ascii=False)}\n"
            f"- Last User Decision: {user_decision.get('decision') or 'None'}\n"
            f"- Selected Finding IDs: {', '.join(user_decision.get('selected_finding_ids', [])) or 'None'}\n"
            f"- User Instructions:\n{user_decision.get('instructions') or 'None'}\n"
            f"- User-Selected Findings:\n{findings_str}\n"
            f"- Next Action: {state.get('next_action')}\n"
        )
        state["continuation_brief"] = continuation
        save_state(task_dir, state)
        return continuation


def resolve_limit_exceeded(
    project: Path,
    decision: str,
    task_id: Optional[str] = None,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """Reject the retired repair-limit bypass; legacy tasks must be migrated and decided."""
    raise WorkflowError("The legacy resolve command cannot bypass feedback review. Run workflow resume, then workflow decide.")


def status_workflow(
    project: Path,
    task_id: Optional[str] = None,
    as_json: bool = False,
) -> int:
    root = project_root(project)
    task_dir = get_task_dir(root, task_id)
    with TaskLock(task_dir):
        state = load_state(task_dir)

        # If task was marked ACCEPTED, verify working tree and HEAD have not drifted
        if state.get("stage") == STAGE_WAITING_ACCEPTANCE_DONE:
            try:
                verify_source_identity(root, state["head_sha"], expected_task_id=state.get("task_id") or task_dir.name)
            except WorkflowError as exc:
                state["stage"] = STAGE_BLOCKED
                state["blocked_from_stage"] = state.get("business_stage")
                state["next_action"] = str(exc)
                save_state(task_dir, state)

        if as_json:
            print(json.dumps(state, indent=2, ensure_ascii=False))
            return 0

        print("========================================")
        print(f"Task ID:       {state.get('task_id')}")
        print(f"Title:         {state.get('title')}")
        print(f"Stage:         {state.get('stage')}")
        print(f"Round:         {state.get('round')}")
        print(f"Head SHA:      {state.get('head_sha')}")
        print(f"Chat URL:      {state.get('chat_url') or 'Not set'}")
        print(f"Model:         {state.get('model') or 'Not specified'}")
        print(f"Feedback ID:   {(state.get('last_feedback') or {}).get('feedback_id') or 'None'}")
        print(f"Diagnosis:     {state.get('is_diagnosis')}")
        print(f"Next Action:   {state.get('next_action')}")
        print("========================================")
        return 0


def cmd_reparse(
    project: Path,
    task_id: Optional[str] = None,
    file_path: Optional[str] = None,
) -> int:
    """Reparses an already-saved raw response file and advances state to WAITING_USER_DECISION on success."""
    root = project_root(project)
    task_dir = get_task_dir(root, task_id)

    with TaskLock(task_dir):
        state = load_state(task_dir)
        eff_stage = (
            (state.get("business_stage") or state.get("blocked_from_stage") or state.get("stage"))
            if state.get("stage") == STAGE_BLOCKED
            else state.get("stage")
        )

        if eff_stage == STAGE_WAITING_PLAN:
            expected_kind = "plan"
            expected_round = state.get("planning_attempt", 1)
        else:
            expected_kind = "review"
            expected_round = state.get("round", 1)

        # F005: only a blocked, unapplied, confirmed transaction can be reparsed.
        if state.get("stage") != STAGE_BLOCKED:
            raise WorkflowError("Reparse is only allowed after a blocked response parse.")
        tx = state.get("active_transaction")
        if not isinstance(tx, dict) or tx.get("applied"):
            raise WorkflowError("No unapplied authoritative response transaction to reparse.")
        validate_transaction_structure(tx, str(state.get("task_id") or task_dir.name))
        if (tx.get("delivery_status") != "CONFIRMED_USER_TURN"
                or tx.get("round") != expected_round
                or tx.get("kind") != expected_kind
                or str(tx.get("head_sha") or "").lower() != str(state.get("head_sha") or "").lower()
                or not tx.get("request_id")
                or (tx.get("chat_url") and tx.get("chat_url") != state.get("chat_url"))):
            raise WorkflowError("Reparse transaction identity / delivery status mismatch.")
        canonical_log = f"logs/round-{expected_round}-{expected_kind}-chatgpt.txt"
        if tx.get("raw_response_path") != canonical_log:
            raise WorkflowError("No pinned response log for this exact transaction.")
        raw_hash = tx.get("raw_response_sha256")
        if not isinstance(raw_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", raw_hash):
            raise WorkflowError("No authoritative raw-response digest; legacy response needs verification.")
        canonical_file = task_dir / canonical_log
        if canonical_file.is_symlink() or not canonical_file.is_file():
            raise WorkflowError("Authoritative raw response log missing/unsafe.")
        original_bytes = canonical_file.read_bytes()
        if hashlib.sha256(original_bytes).hexdigest() != raw_hash:
            raise WorkflowError("Authoritative raw response log changed since delivery.")

        raw_text = None
        logs_dir = task_dir / "logs"
        if file_path:
            fp = Path(file_path)
            if not fp.is_file():
                fp = root / file_path
            if not fp.is_file():
                raise WorkflowError(f"Response file not found: {file_path}")
            raw_text = fp.read_text(encoding="utf-8")
        else:
            candidates = [
                logs_dir / f"round-{expected_round}-{expected_kind}-chatgpt.txt",
                logs_dir / f"round-{expected_round}-chatgpt.txt",
            ]
            for c in candidates:
                if c.is_file() and c.stat().st_size > 0:
                    raw_text = c.read_text(encoding="utf-8")
                    break
            if raw_text is None:
                raise WorkflowError(f"No saved response file found for round {expected_round} in {logs_dir}.")

        if raw_text.encode("utf-8") != original_bytes:
            raise WorkflowError("Reparse file differs from the pinned authoritative response.")

        parsed = parse_and_validate_review_response(
            response_text=raw_text,
            expected_task_id=state["task_id"],
            expected_round=expected_round,
            expected_head_sha=state["head_sha"],
            expected_stage=eff_stage,
        )

        if not parsed["valid"]:
            print(f"Reparse validation failed: {parsed['reason']}", file=sys.stderr)
            return 1

        pdata = parsed["data"]
        updated_state = apply_review_decision(
            task_dir=task_dir,
            decision=pdata["decision"],
            findings=pdata.get("findings", []),
            reviewed_sha=state["head_sha"],
            next_action=pdata.get("next_action", ""),
            is_simulated=state.get("is_simulated_test", False),
            feedback_data=pdata,
            raw_response=raw_text,
            raw_log_path=f"logs/round-{expected_round}-{expected_kind}-chatgpt.txt",
        )
        if updated_state.get("active_transaction"):
            updated_state["active_transaction"]["applied"] = True
        save_state(task_dir, updated_state)
        fb_id = (updated_state.get("last_feedback") or {}).get("feedback_id")
        print(f"Reparse succeeded. State updated to {updated_state.get('stage')}. Feedback ID: {fb_id}")
        return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity single-entry workflow CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # start
    p_start = subparsers.add_parser("start", help="Initialize new workflow task")
    p_start.add_argument("--project", default=".", help="Project path")
    p_start.add_argument("--title", required=True, help="Task title")
    p_start.add_argument("--task-id", help="Explicit task ID")
    p_start.add_argument("--slug", help="Task slug")
    p_start.add_argument("--chat-url", help="ChatGPT conversation URL")
    p_start.add_argument("--model", help="ChatGPT model (no default silent replacement)")
    p_start.add_argument("--thinking-mode", help="Reasoning/thinking mode")
    p_start.add_argument("--repo-url", help="Public/safe remote git repository URL")
    p_start.add_argument("--pr-url", help="Pull Request URL")

    # status
    p_status = subparsers.add_parser("status", help="Show task status")
    p_status.add_argument("--project", default=".", help="Project path")
    p_status.add_argument("--task-id", help="Task ID (default: active pointer)")
    p_status.add_argument("--json", action="store_true", help="Output JSON")

    # record-work
    p_rec = subparsers.add_parser("record-work", help="Record real git commit and structured test evidence")
    p_rec.add_argument("--project", default=".", help="Project path")
    p_rec.add_argument("--task-id", help="Task ID")
    p_rec.add_argument("--head-sha", help="Git commit SHA (default: git rev-parse HEAD)")
    p_rec.add_argument("--test-evidence", required=True, help="Structured test evidence string or file path")
    p_rec.add_argument("--summary", help="Summary of work completed")

    # exchange
    p_ex = subparsers.add_parser("exchange", help="Exchange prompt and parse ChatGPT response")
    p_ex.add_argument("--project", default=".", help="Project path")
    p_ex.add_argument("--task-id", help="Task ID")
    p_ex.add_argument("--chat-url", help="ChatGPT conversation URL")
    p_ex.add_argument("--tab-id", help="Target tab ID")
    p_ex.add_argument("--timeout", type=int, default=180, help="Response timeout")
    p_ex.add_argument("--model", help="Expected model name")
    p_ex.add_argument("--thinking-mode", help="Expected thinking mode")
    p_ex.add_argument("--dry-run", action="store_true", help="Print request without sending")

    # resume
    p_res = subparsers.add_parser("resume", help="Resume workflow or switch chat URL")
    p_res.add_argument("--project", default=".", help="Project path")
    p_res.add_argument("--task-id", help="Task ID")
    p_res.add_argument("--chat-url", help="New ChatGPT conversation URL")

    # decide
    p_decide = subparsers.add_parser("decide", help="Record the user's decision about saved GPT feedback")
    p_decide.add_argument("--project", default=".", help="Project path")
    p_decide.add_argument("--task-id", help="Task ID")
    p_decide.add_argument("--feedback-id", required=True, help="Exact current feedback ID shown by status or exchange")
    p_decide.add_argument("--decision", required=True, choices=sorted(VALID_USER_DECISIONS), help="User decision")
    p_decide.add_argument("--instructions", required=True, help="User instructions for CONTINUE, FINISH, or ABORT")
    p_decide.add_argument("--finding", action="append", default=[], dest="finding_ids", help="Finding ID to include in the selected work scope; may be repeated")

    # resolve (retained only to fail closed for legacy scripts)
    p_resolv = subparsers.add_parser("resolve", help="Reject legacy repair-limit bypass; migrate old tasks with resume and decide")
    p_resolv.add_argument("--project", default=".", help="Project path")
    p_resolv.add_argument("--task-id", help="Task ID")
    p_resolv.add_argument("--decision", required=True, choices=["CONTINUE", "ABORT"], help="Human decision")
    p_resolv.add_argument("--notes", help="Resolution justification / notes")

    # reparse
    p_reparse = subparsers.add_parser("reparse", help="Reparse saved response from logs and advance state")
    p_reparse.add_argument("--project", default=".", help="Project path")
    p_reparse.add_argument("--task-id", help="Task ID")
    p_reparse.add_argument("--file", help="Specific response file path to reparse")

    args = parser.parse_args(argv)

    try:
        if args.command == "start":
            st = start_workflow(
                project=Path(args.project),
                title=args.title,
                task_id=args.task_id,
                slug=args.slug,
                chat_url=args.chat_url,
                model=args.model,
                thinking_mode=args.thinking_mode,
                repo_url=args.repo_url,
                pr_url=args.pr_url,
            )
            print(f"TASK_ID={st['task_id']}")
            print(f"STAGE={st['stage']}")
            print(f"HEAD_SHA={st['head_sha']}")
            return 0

        if args.command == "status":
            return status_workflow(Path(args.project), task_id=args.task_id, as_json=args.json)

        if args.command == "record-work":
            st = record_work(
                project=Path(args.project),
                task_id=args.task_id,
                head_sha=args.head_sha,
                test_evidence=args.test_evidence,
                summary=args.summary,
            )
            print(f"STAGE={st['stage']}")
            print(f"ROUND={st['round']}")
            print(f"HEAD_SHA={st['head_sha']}")
            return 0

        if args.command == "exchange":
            root = project_root(Path(args.project))
            td = get_task_dir(root, args.task_id)
            res = execute_exchange(
                task_dir=td,
                chat_url=args.chat_url,
                target_tab_id=args.tab_id,
                timeout=args.timeout,
                expected_model=args.model,
                expected_thinking=args.thinking_mode,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("status") in ("SUCCESS", "ACCEPTED", "DRY_RUN") else 1

        if args.command == "resume":
            brief = resume_workflow(
                project=Path(args.project),
                task_id=args.task_id,
                chat_url=args.chat_url,
            )
            print(brief)
            return 0

        if args.command == "decide":
            st = decide_user_feedback(
                project=Path(args.project),
                task_id=args.task_id,
                feedback_id=args.feedback_id,
                decision=args.decision,
                instructions=args.instructions,
                finding_ids=args.finding_ids,
            )
            print(f"STAGE={st['stage']}")
            print(f"FEEDBACK_ID={st['last_feedback']['feedback_id']}")
            print(f"DECISION={st['last_user_decision']['decision']}")
            print(f"NEXT_ACTION={st['next_action']}")
            return 0

        if args.command == "resolve":
            st = resolve_limit_exceeded(
                project=Path(args.project),
                decision=args.decision,
                task_id=args.task_id,
                notes=args.notes,
            )
            print(f"STAGE={st['stage']}")
            print(f"NEXT_ACTION={st['next_action']}")
            return 0

        if args.command == "reparse":
            return cmd_reparse(
                project=Path(args.project),
                task_id=args.task_id,
                file_path=args.file,
            )

    except WorkflowBusyError as exc:
        print(f"Workflow busy: {exc}", file=sys.stderr)
        return 5
    except WorkflowError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Unexpected error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())

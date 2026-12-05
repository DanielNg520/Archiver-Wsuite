"""commands
────
Telegram bot command parsing and CLI execution for archiver-suite.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
import re
import subprocess
import tempfile
import time
import typing

_CMD_PATTERN = (
    r"^/\s*(record|ar_add|ar-add|re_add|re-add|remove|list|recstatus|daily)"
    r"(?:@[a-zA-Z0-9_]+)?(?:\s+(.*))?$"
)
_CMD_RE = re.compile(_CMD_PATTERN, re.IGNORECASE)


_VALID_HANDLE_RE = re.compile(r"^[A-Za-z0-9_.]{1,64}$")
_VALID_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_command(text: str) -> tuple[str, str | None] | None:
    match = _CMD_RE.match(text.strip())
    if not match:
        return None
    cmd, args = match.group(1).lower(), match.group(2)

    if cmd == "ar-add":
        cmd = "ar_add"
    elif cmd == "re-add":
        cmd = "re_add"

    if cmd in ("record", "ar_add", "re_add", "remove"):
        if not args:
            return None
        handle = args.strip()
        if handle.startswith("@"):
            handle = handle[1:]
        if not _VALID_HANDLE_RE.match(handle):
            return None
        return (cmd, handle)

    if cmd == "list":
        return ("list", None)
    if cmd == "recstatus":
        return ("status", None)
    if cmd == "daily":
        day_str = (args or "").strip()
        if not day_str:
            return ("daily", None)
        if not _VALID_DAY_RE.match(day_str):
            return None
        try:
            date.fromisoformat(day_str)
        except ValueError:
            return None
        return ("daily", day_str)

    return None


def usage_hint(text: str) -> str | None:
    """Return a usage hint for malformed handle commands, or None."""
    if parse_command(text) is not None:
        return None
    match = _CMD_RE.match(text.strip())
    if not match:
        return None
    cmd = match.group(1).lower().replace("-", "_")
    if cmd == "daily":
        return "Usage: /daily [YYYY-MM-DD]"
    if cmd not in ("record", "ar_add", "re_add", "remove"):
        return None
    return f"Usage: /{cmd} <handle> (letters, digits, _ or ., max 64)"


def run_cli(
    argv: list[str], timeout_s: float = 30.0
) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return proc.returncode, proc.stdout + proc.stderr
    except subprocess.TimeoutExpired:
        return -1, f"command timed out after {timeout_s}s"
    except OSError as err:
        return -1, str(err)


def start_record(
    recorder_bin: str, handle: str, log_dir: Path | None = None
) -> tuple[subprocess.Popen, typing.IO[bytes]]:
    argv = [recorder_bin, "record", "--user", handle]
    log: typing.IO[bytes] | None = None
    try:
        if log_dir is not None:
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                log = open(log_dir / f"{handle}.log", "w+b")
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                log.write(f"=== {stamp} {argv} ===\n".encode("utf-8"))
                log.flush()
            except OSError:
                if log is not None:
                    try:
                        log.close()
                    except OSError:
                        pass
                    log = None
        if log is None:
            log = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        return proc, log
    except BaseException:
        if log is not None:
            log.close()
        raise


def wait_record(
    proc: subprocess.Popen, log: typing.IO[bytes]
) -> tuple[int, str]:
    try:
        proc.wait()
        log.seek(0)
        output = log.read().decode("utf-8", errors="replace")
        return proc.returncode, output
    finally:
        log.close()


def start_detached(
    argv: list[str], log_path: Path
) -> subprocess.Popen:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, "a", encoding="utf-8") as log_file:
        log_file.write(f"=== {stamp} {argv} ===\n")
        log_file.flush()
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

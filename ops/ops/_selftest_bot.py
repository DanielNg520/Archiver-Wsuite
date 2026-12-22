"""
ops._selftest_bot
─────────────────
Regression coverage for the `ops.bot` package and its two new seams:
commands, state, telegram API client, loop runner, env file parsing,
and platform service unit generation.

Run: python3 -m ops._selftest_bot
Style matches the other _selftest scripts: plain asserts, checkmark per
assertion, nonzero exit on first failure.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import core.heartbeat
import core.paths
from core.daily_report import record_user_scan
from core.env import read_env_file
from core.store import ItemStore
from core.platform import service
import ops.cli
from ops.bot import commands, loop
from ops.bot.state import BotState
from ops.bot.telegram import BotAPI, TelegramError

_checks = 0


def ok(cond: bool, label: str) -> None:
    global _checks
    if not cond:
        raise AssertionError(f"✗ {label}")
    _checks += 1
    print(f"✓ {label}")


def test_parse_command() -> None:
    ok(commands.parse_command("/record alice") == ("record", "alice"),
       "parse_command: record with handle")
    ok(commands.parse_command("/record @alice") == ("record", "alice"),
       "parse_command: @ stripped once")
    ok(commands.parse_command("/record@MyBot alice") == ("record", "alice"),
       "parse_command: /record@MyBot alice")
    ok(commands.parse_command("/re-add bob") == ("re_add", "bob"),
       "parse_command: /re-add alias")
    ok(commands.parse_command("/ar-add bob") == ("ar_add", "bob"),
       "parse_command: /ar-add alias")
    ok(commands.parse_command("/record") is None,
       "parse_command: record with no handle -> None")
    ok(commands.parse_command("/record   ") is None,
       "parse_command: record with whitespace handle -> None")
    ok(commands.parse_command("/list extra") == ("list", None),
       "parse_command: /list extra -> ('list', None)")
    ok(commands.parse_command("/recstatus") == ("status", None),
       "parse_command: /recstatus -> ('status', None)")
    ok(commands.parse_command("/foo") is None,
       "parse_command: unknown /foo -> None")
    ok(commands.parse_command("plain text") is None,
       "parse_command: plain text -> None")
    ok(commands.parse_command("/RECORD x") == ("record", "x"),
       "parse_command: case-insensitive /RECORD x")


def test_run_cli() -> None:
    rc, out = commands.run_cli(["/bin/echo", "hi"])
    ok(rc == 0 and "hi" in out, "run_cli: /bin/echo hi -> (0, contains 'hi')")

    rc, _ = commands.run_cli(["/bin/false"])
    ok(rc != 0, "run_cli: /bin/false -> nonzero")

    rc, out = commands.run_cli(["/no/such/binary_ops_selftest"])
    ok(rc == -1 and isinstance(out, str),
       "run_cli: missing binary -> (-1, str) without raising")

    rc, out = commands.run_cli(["/bin/sleep", "5"], timeout_s=0.2)
    ok(rc == -1 and isinstance(out, str),
       "run_cli: timeout -> (-1, str) without raising")


def test_bot_state() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        s = BotState(root)
        ok(s.get_offset() == 0, "BotState: offset defaults to 0")
        s.set_offset(42)
        ok(s.get_offset() == 42, "BotState: offset round-trips")

        ok(s.get_report(12345) is None, "BotState: get_report defaults None")
        s.set_report(12345, 999)
        ok(s.get_report(12345) == 999, "BotState: get_report returns set id")

        s2 = BotState(root)
        ok(s2.get_report(12345) == 999,
           "BotState: report survives new BotState instance")
        s2.clear_report(12345)
        ok(
            s2.get_report(12345) is None,
            "BotState: clear_report clears report",
        )

        s3 = BotState(root)
        ok(s3.get_report(12345) is None,
           "BotState: clear survives new BotState instance")

        s.track(100, 1, 1000.0)
        s.track(100, 1, 1000.0)
        ok(len(s.due(2000.0, 500.0)) == 1, "BotState: track is idempotent")

        s.track(100, 2, 1500.0)
        ok(s.due(1600.0, 500.0) == [(100, 1, 1000.0)],
           "BotState: due honours age")
        ok(len(s.due(2100.0, 500.0)) == 2,
           "BotState: due returns both when both are old enough")

        s.forget(100, 1)
        ok((100, 1, 1000.0) not in s.due(3000.0, 0.0),
           "BotState: forget removes message entry")

        (root / "sent.json").write_text("{corrupt json content")
        ok(s.due(5000.0, 0.0) == [],
           "BotState: corrupt sent.json reads as empty without raising")


def test_telegram_api() -> None:
    recorded_req: list[urllib.request.Request] = []

    class FakeResp:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

        def close(self) -> None:
            pass

    def fake_urlopen(
        req: urllib.request.Request, timeout: float = 30.0
    ) -> FakeResp:
        recorded_req.append(req)
        return FakeResp(b'{"ok": true, "result": {"message_id": 42}}')

    api = BotAPI("TEST_TOKEN_123", urlopen=fake_urlopen)
    mid = api.send_message(100, "hello")
    ok(mid == 42, "telegram: successful sendMessage returns message_id")
    ok(len(recorded_req) == 1, "telegram: fake urlopen called once")
    req = recorded_req[0]
    ok(req.full_url.endswith("/sendMessage"),
       "telegram: request URL ends with /sendMessage")
    body = json.loads(req.data.decode("utf-8"))
    ok(body == {"chat_id": 100, "text": "hello"},
       "telegram: sendMessage body is JSON")

    token = "SECRET_TOKEN_999"
    err_url = f"https://api.telegram.org/bot{token}/deleteMessage"
    desc = "Bad Request: message to delete not found"
    err_body = io.BytesIO(
        json.dumps({"ok": False, "description": desc}).encode("utf-8")
    )
    http_err = urllib.error.HTTPError(
        err_url, 400, "Bad Request", {}, err_body  # type: ignore
    )

    def failing_urlopen(
        req: urllib.request.Request, timeout: float = 30.0
    ) -> Any:
        raise http_err

    api_err = BotAPI(token, urlopen=failing_urlopen)
    caught = False
    try:
        api_err.delete_message(100, 200)
    except TelegramError as exc:
        caught = True
        err_msg = str(exc)
        ok(desc in err_msg,
           "telegram: TelegramError text contains error description")
        ok(token not in err_msg,
           "telegram: TelegramError text never contains token")

    ok(caught, "telegram: HTTPError raised as TelegramError")
    ok(
        token not in repr(api_err),
        "telegram: repr(api) does not contain token",
    )

    def url_error_urlopen(
        req: urllib.request.Request, timeout: float = 30.0
    ) -> Any:
        raise urllib.error.URLError(req.full_url)

    api_url = BotAPI(token, urlopen=url_error_urlopen)
    caught_url = False
    try:
        api_url.delete_message(100, 200)
    except TelegramError as exc:
        caught_url = True
        err_msg = str(exc)
        ok(
            token not in err_msg,
            "telegram: URLError text never contains token",
        )
        ok(
            "<token>" in err_msg,
            "telegram: URLError text contains <token>",
        )

    ok(caught_url, "telegram: URLError raised as TelegramError")


def test_loop_run() -> None:
    class FakeBotAPI:
        def __init__(
            self, batches: list[list[dict[str, Any]]] | None = None
        ) -> None:
            self.batches = list(batches or [])
            self.sent: list[tuple[int, str]] = []
            self.deleted: list[tuple[int, int]] = []
            self.next_id = 100
            self.fail_delete = False

        def get_updates(
            self, offset: int, timeout: int = 30
        ) -> list[dict[str, Any]]:
            if self.batches:
                return self.batches.pop(0)
            return []

        def set_my_commands(self, commands: Any) -> None:
            return None

        def send_message(self, chat_id: int, text: str) -> int:
            self.next_id += 1
            self.sent.append((chat_id, text))
            return self.next_id

        def delete_message(self, chat_id: int, message_id: int) -> None:
            if self.fail_delete:
                raise TelegramError("delete failed")
            self.deleted.append((chat_id, message_id))

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        state = BotState(root / "state")
        lock_path = root / "tiktok.lock"
        bins = {"recorder": "/bin/echo", "archiver": "/bin/echo"}
        curr_time = 1000.0

        def fake_clock() -> float:
            return curr_time

        up_allowed = {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "from": {"id": 111},
                "chat": {"id": 111},
                "text": "/recstatus",
                "date": 1000,
            },
        }
        up_unallowed = {
            "update_id": 2,
            "message": {
                "message_id": 20,
                "from": {"id": 999},
                "chat": {"id": 999},
                "text": "/recstatus",
                "date": 1000,
            },
        }
        up_list = {
            "update_id": 3,
            "message": {
                "message_id": 30,
                "from": {"id": 111},
                "chat": {"id": 111},
                "text": "/list",
                "date": 1010,
            },
        }
        api = FakeBotAPI([[up_allowed, up_unallowed], [up_list]])

        iteration = 0
        t0 = 2000.0
        t_fail = 0.0
        saved_rep_id: int | None = None
        cmd_tracked = False
        kept_at_30h = False

        def should_stop() -> bool:
            nonlocal iteration, curr_time, t_fail, saved_rep_id
            nonlocal cmd_tracked, kept_at_30h
            if iteration == 1:
                cmd_tracked = any(
                    c == 111 and m == 10
                    for c, m, _ in state.due(curr_time, 0.0)
                )
            elif iteration == 2:
                core.heartbeat.write_atomic(
                    lock_path, {"pid": os.getpid(), "username": "alice"}
                )
            elif iteration == 3:
                saved_rep_id = state.get_report(111)
                lock_path.unlink()
            elif iteration == 4:
                core.heartbeat.write_atomic(
                    lock_path, {"pid": os.getpid(), "username": "bob"}
                )
            elif iteration == 5:
                state.track(111, 555, t0)
                curr_time = t0 + 24 * 3600 + 10
            elif iteration == 6:
                t_fail = curr_time
                state.track(111, 777, t_fail)
                api.fail_delete = True
                curr_time = t_fail + 30 * 3600
            elif iteration == 7:
                kept_at_30h = any(
                    c == 111 and m == 777
                    for c, m, _ in state.due(curr_time, 0.0)
                )
                curr_time = t_fail + 48 * 3600
            elif iteration >= 8:
                return True
            iteration += 1
            return False

        loop.run(
            api,  # type: ignore
            state,
            allowed=frozenset([111]),
            lock_path=lock_path,
            bins=bins,
            poll_interval_s=0,
            clock=fake_clock,
            should_stop=should_stop,
        )

        ok(
            (111, "Not recording anyone.") in api.sent,
            "loop: /recstatus replied 'Not recording anyone.'",
        )
        ok(
            not any(chat == 999 for chat, _ in api.sent),
            "loop: unallowed sender got no reply",
        )
        ok(state.get_offset() == 4, "loop: offset advanced past updates")
        ok(cmd_tracked, "loop: allowed command message was tracked")

        ok((111, "config list") in api.sent, "loop: /list replied with echo")

        ok(
            any(
                chat == 111 and "recording started: @alice" in txt
                for chat, txt in api.sent
            ),
            "loop: lock write sent recording started broadcast",
        )
        ok(
            any(
                chat == 111 and "recording ended: @alice" in txt
                for chat, txt in api.sent
            ),
            "loop: lock removal sent recording ended broadcast",
        )

        ok(saved_rep_id is not None, "loop: previous report id existed")
        ok(
            (111, saved_rep_id) in api.deleted,
            "loop: second recording start deleted previous report",
        )

        ok(
            (111, 555) in api.deleted,
            "loop: deletion sweep deleted message after 24h",
        )
        ok(
            not any(
                c == 111 and m == 555 for c, m, _ in state.due(curr_time, 0.0)
            ),
            "loop: 24h deleted message forgotten from state",
        )
        ok(kept_at_30h, "loop: failed delete kept in state at 30h")
        ok(
            not any(
                c == 111 and m == 777 for c, m, _ in state.due(curr_time, 0.0)
            ),
            "loop: failed delete forgotten from state at 48h",
        )


def test_read_env_file() -> None:
    with tempfile.TemporaryDirectory() as td:
        env_path = Path(td) / "test.env"
        env_path.write_text(
            "# comment\n"
            "   # leading whitespace comment\n"
            "\n"
            "KEY1=value1\n"
            'KEY2="quoted value"\n'
            "KEY3='single quoted'\n"
            "KEY4=val=with=equals\n"
            "NO_EQUALS_HERE\n",
            encoding="utf-8",
        )
        res = read_env_file(env_path)
        ok(res.get("KEY1") == "value1", "read_env_file: simple key-value")
        ok(res.get("KEY2") == "quoted value",
           "read_env_file: double quotes stripped")
        ok(res.get("KEY3") == "single quoted",
           "read_env_file: single quotes stripped")
        ok(res.get("KEY4") == "val=with=equals",
           "read_env_file: value containing '=' kept whole")
        ok("NO_EQUALS_HERE" not in res,
           "read_env_file: line without '=' skipped")

        missing = read_env_file(Path(td) / "missing.env")
        ok(missing == {}, "read_env_file: missing file returns {}")


def test_service_unit() -> None:
    if sys.platform == "darwin":
        print("skip: core.platform.service checks on macOS")
        return

    spec_kc = service.JobSpec(
        label="com.duy.bot",
        program="/bin/true",
        keep_children=True,
    )
    unit_kc = service._service_unit(spec_kc)
    ok(
        "KillMode=process" in unit_kc,
        "service: keep_children daemon unit contains KillMode=process",
    )

    spec_def = service.JobSpec(
        label="com.duy.bot",
        program="/bin/true",
    )
    unit_def = service._service_unit(spec_def)
    ok(
        "KillMode=process" not in unit_def,
        "service: default daemon unit does not contain KillMode=process",
    )

    spec_cal = service.JobSpec(
        label="com.duy.bot",
        program="/bin/true",
        kind="calendar",
        keep_children=True,
    )
    unit_cal = service._service_unit(spec_cal)
    ok(
        "KillMode=process" not in unit_cal,
        "service: calendar unit with keep_children has no KillMode=process",
    )


def test_parse_command_handles() -> None:
    ok(commands.parse_command("/record -rf") is None,
       "parse_command: rejects handle with -rf")
    ok(commands.parse_command("/record a b") is None,
       "parse_command: rejects handle with space")
    ok(commands.parse_command("/re_add @") is None,
       "parse_command: rejects bare @ handle")
    ok(commands.parse_command("/record " + "a" * 65) is None,
       "parse_command: rejects 65-char handle")
    ok(commands.parse_command("/record @some.user_1") == (
           "record", "some.user_1"),
       "parse_command: accepts valid @some.user_1")


def test_read_env_file_export_and_comments() -> None:
    with tempfile.TemporaryDirectory() as td:
        env_path = Path(td) / "test.env"
        env_path.write_text(
            "export KEY=v\n"
            "A=val # comment\n"
            "B=a#b\n"
            'C="x # y"\n'
            'D="tok" # c\n'
            "E='x' # c\n"
            'F="abc\n'
            'G="a"b\n',
            encoding="utf-8",
        )
        res = read_env_file(env_path)
        ok(res.get("KEY") == "v",
           "read_env_file: export KEY=v stripped")
        ok(res.get("A") == "val",
           "read_env_file: inline comment stripped")
        ok(res.get("B") == "a#b",
           "read_env_file: hash without space kept")
        ok(res.get("C") == "x # y",
           "read_env_file: quoted hash kept")
        ok(res.get("D") == "tok",
           "read_env_file: double-quoted value with comment stripped")
        ok(res.get("E") == "x",
           "read_env_file: single-quoted value with comment stripped")
        ok(res.get("F") == '"abc',
           "read_env_file: unterminated quote kept")
        ok(res.get("G") == '"a"b',
           "read_env_file: quote followed by text kept")


def test_broadcast_retry() -> None:
    class FlakyBotAPI:
        def __init__(self) -> None:
            self.calls = 0
            self.sent_id: int | None = None

        def send_message(self, chat_id: int, text: str) -> int:
            self.calls += 1
            if self.calls == 1:
                raise TelegramError("first call transient failure")
            self.sent_id = 501
            return self.sent_id

    class FailingBotAPI:
        def send_message(self, chat_id: int, text: str) -> int:
            raise TelegramError("always fails")

    class WorkingBotAPI:
        def send_message(self, chat_id: int, text: str) -> int:
            return 601

    sleep_calls: list[float] = []
    orig_sleep = loop.time.sleep
    loop.time.sleep = lambda sec: sleep_calls.append(sec)
    try:
        chat = 12345
        allowed = frozenset([chat])

        with tempfile.TemporaryDirectory() as td:
            state = BotState(Path(td))
            api = FlakyBotAPI()
            failed = loop._broadcast(
                api,
                state,
                allowed,
                current_user="alice",
                prev_user=None,
                clock=lambda: 1000.0,
            )
            ok(
                failed == frozenset([chat]),
                "broadcast retry: flaky returns failed chat on first call",
            )
            ok(api.calls == 1,
               "broadcast retry: exactly one send attempt made")
            ok(state.get_report(chat) is None,
               "broadcast retry: report is None after failure")
            ok(len(sleep_calls) == 0,
               "broadcast retry: loop.time.sleep is never called")

            failed2 = loop._broadcast(
                api,
                state,
                frozenset([chat]),
                current_user="alice",
                prev_user=None,
                clock=lambda: 1000.0,
            )
            ok(failed2 == frozenset(),
               "broadcast retry: second call returns empty frozenset")
            ok(
                api.sent_id is not None
                and state.get_report(chat) == api.sent_id,
                "broadcast retry: successful attempt updates report",
            )

        with tempfile.TemporaryDirectory() as td:
            state = BotState(Path(td))
            api_fail = FailingBotAPI()
            failed_fail = loop._broadcast(
                api_fail,
                state,
                allowed,
                current_user="alice",
                prev_user=None,
                clock=lambda: 1000.0,
            )
            ok(
                failed_fail == frozenset([chat]),
                "broadcast retry: persistent failure returns failed chat",
            )
            ok(
                state.get_report(chat) is None,
                "broadcast retry: persistent failure leaves report None",
            )

        with tempfile.TemporaryDirectory() as td:
            state = BotState(Path(td))
            api_work = WorkingBotAPI()
            failed_end = loop._broadcast(
                api_work,
                state,
                allowed,
                current_user=None,
                prev_user="alice",
                clock=lambda: 1000.0,
            )
            ok(
                failed_end == frozenset(),
                "broadcast retry: end notice returns empty frozenset",
            )
    finally:
        loop.time.sleep = orig_sleep


def test_loop_broadcast_retry_nonblocking() -> None:
    class FakeBotAPI:
        def __init__(self) -> None:
            self.send_calls = 0
            self.updates_calls = 0
            self.sent: list[tuple[int, str]] = []

        def get_updates(
            self, offset: int, timeout: int = 30
        ) -> list[dict[str, Any]]:
            self.updates_calls += 1
            return []

        def set_my_commands(self, commands: Any) -> None:
            return None

        def send_message(self, chat_id: int, text: str) -> int:
            self.send_calls += 1
            if self.send_calls <= 2:
                raise TelegramError("first two calls fail")
            self.sent.append((chat_id, text))
            return 999

    sleep_calls: list[float] = []
    orig_sleep = loop.time.sleep
    loop.time.sleep = lambda sec: sleep_calls.append(sec)

    try:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = BotState(root / "state")
            lock_path = root / "tiktok.lock"
            bins = {"recorder": "/bin/echo", "archiver": "/bin/echo"}
            core.heartbeat.write_atomic(
                lock_path, {"pid": os.getpid(), "username": "alice"}
            )
            api = FakeBotAPI()
            passes = 0

            def should_stop() -> bool:
                nonlocal passes
                if passes >= 5:
                    return True
                passes += 1
                return False

            loop.run(
                api,  # type: ignore
                state,
                allowed=frozenset([111]),
                lock_path=lock_path,
                bins=bins,
                poll_interval_s=0,
                clock=lambda: 1000.0,
                should_stop=should_stop,
            )

            ok(
                len(api.sent) == 1,
                "loop nonblocking: start notice sent exactly once",
            )
            ok(
                state.get_report(111) == 999,
                "loop nonblocking: report was set",
            )
            ok(
                api.updates_calls == 5,
                "loop nonblocking: get_updates called on every pass",
            )
            ok(
                not any(sec > 0 for sec in sleep_calls),
                "loop nonblocking: sleep never called with positive value",
            )
    finally:
        loop.time.sleep = orig_sleep


def test_usage_hint() -> None:
    hint_rec = "Usage: /record <handle> (letters, digits, _ or ., max 64)"
    hint_ar = "Usage: /ar_add <handle> (letters, digits, _ or ., max 64)"
    hint_rem = "Usage: /remove <handle> (letters, digits, _ or ., max 64)"

    ok(commands.usage_hint("/record -rf") == hint_rec,
       "usage_hint: /record -rf returns record usage hint")
    ok(commands.usage_hint("/record") == hint_rec,
       "usage_hint: /record returns record usage hint")
    ok(commands.usage_hint("/ar-add @") == hint_ar,
       "usage_hint: /ar-add @ returns ar_add usage hint")
    ok(commands.usage_hint("/remove a b") == hint_rem,
       "usage_hint: /remove a b returns remove usage hint")
    ok(commands.usage_hint("/record alice") is None,
       "usage_hint: /record alice returns None")
    ok(commands.usage_hint("/list") is None,
       "usage_hint: /list returns None")
    ok(commands.usage_hint("/foo") is None,
       "usage_hint: /foo returns None")
    ok(commands.usage_hint("hello") is None,
       "usage_hint: hello returns None")

    class FakeBotAPI:
        def __init__(self, updates: list[dict[str, Any]]) -> None:
            self.updates = list(updates)
            self.sent: list[tuple[int, str]] = []
            self.next_id = 200

        def get_updates(
            self, offset: int, timeout: int = 30
        ) -> list[dict[str, Any]]:
            res = self.updates
            self.updates = []
            return res

        def send_message(self, chat_id: int, text: str) -> int:
            self.next_id += 1
            self.sent.append((chat_id, text))
            return self.next_id

    update_msg = {
        "update_id": 1,
        "message": {
            "message_id": 77,
            "from": {"id": 111},
            "chat": {"id": 111},
            "text": "/record -rf",
            "date": 1000,
        },
    }
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        state = BotState(root / "state")
        lock_path = root / "tiktok.lock"
        bins = {"recorder": "/bin/echo", "archiver": "/bin/echo"}
        api = FakeBotAPI([update_msg])
        loop._process_updates(
            api,
            state,
            allowed=frozenset([111]),
            bins=bins,
            lock_path=lock_path,
            clock=lambda: 1000.0,
        )
        ok(
            len(api.sent) == 1
            and api.sent[0][1].startswith("Usage: /record"),
            "usage_hint: sent hint starting with Usage: /record",
        )
        ok(
            any(c == 111 and m == 77 for c, m, _ in state.due(1000.0, 0.0)),
            "usage_hint: update message id tracked in state",
        )


def test_daily_command_and_state() -> None:
    ok(
        commands.parse_command("/daily") == ("daily", None),
        "parse_command: /daily -> ('daily', None)",
    )
    ok(
        commands.parse_command("/daily@MyBot 2026-11-14")
        == ("daily", "2026-11-14"),
        "parse_command: /daily@MyBot 2026-11-14",
    )
    ok(
        commands.parse_command("/daily bad-date") is None,
        "parse_command: /daily bad-date -> None",
    )
    ok(
        commands.parse_command("/daily 2026-02-31") is None,
        "parse_command: /daily 2026-02-31 -> None",
    )
    ok(
        commands.usage_hint("/daily bad") == "Usage: /daily [YYYY-MM-DD]",
        "usage_hint: /daily bad",
    )
    ok(
        commands.usage_hint("/daily") is None,
        "usage_hint: /daily -> None",
    )

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        s = BotState(root)
        ok(
            s.get_daily_report_date() is None,
            "BotState: get_daily_report_date defaults None",
        )
        s.set_daily_report_date("2026-11-14")
        ok(
            s.get_daily_report_date() == "2026-11-14",
            "BotState: get_daily_report_date returns set day",
        )
        s2 = BotState(root)
        ok(
            s2.get_daily_report_date() == "2026-11-14",
            "BotState: daily_report_date survives new BotState instance",
        )


def test_loop_daily_report() -> None:
    class FakeBotAPI:
        def __init__(
            self,
            batches: list[list[dict[str, Any]]] | None = None,
            fail_counts: dict[int, int] | None = None,
        ) -> None:
            self.batches = list(batches or [])
            self.fail_counts = dict(fail_counts or {})
            self.attempts: dict[int, int] = {}
            self.sent: list[tuple[int, str]] = []
            self.sent_ids: list[tuple[int, int]] = []
            self.next_id = 300

        def get_updates(
            self, offset: int, timeout: int = 30
        ) -> list[dict[str, Any]]:
            if self.batches:
                return self.batches.pop(0)
            return []

        def set_my_commands(self, commands: Any) -> None:
            return None

        def send_message(self, chat_id: int, text: str) -> int:
            self.attempts[chat_id] = self.attempts.get(chat_id, 0) + 1
            rem = self.fail_counts.get(chat_id, 0)
            if rem > 0:
                self.fail_counts[chat_id] = rem - 1
                raise TelegramError(f"transient failure for {chat_id}")
            self.next_id += 1
            self.sent.append((chat_id, text))
            self.sent_ids.append((chat_id, self.next_id))
            return self.next_id

    def _run_passes(
        api: FakeBotAPI,
        state: BotState,
        allowed: frozenset[int],
        lock_path: Path,
        bins: dict[str, str],
        cfg_dir: Path,
        db_path: Path,
        ts: float,
        n_passes: int = 1,
    ) -> None:
        passes = 0

        def should_stop() -> bool:
            nonlocal passes
            if passes >= n_passes:
                return True
            passes += 1
            return False

        loop.run(
            api,  # type: ignore
            state,
            allowed=allowed,
            lock_path=lock_path,
            bins=bins,
            config_dir=cfg_dir,
            db_path=db_path,
            daily_report_hour=21,
            poll_interval_s=0,
            clock=lambda: ts,
            should_stop=should_stop,
        )

    today_key = "2026-11-14"
    t_2030 = datetime(2026, 11, 14, 20, 30, 0).astimezone().timestamp()
    t_2115 = datetime(2026, 11, 14, 21, 15, 0).astimezone().timestamp()
    t_2200 = datetime(2026, 11, 14, 22, 0, 0).astimezone().timestamp()

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg_dir = root / "cfg"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.toml").write_text(
            '[platform.x]\nusers = ["alice", "bob", "carol"]\n',
            encoding="utf-8",
        )
        (cfg_dir / ".env").write_text("ENABLED_PLATFORMS=x\n", encoding="utf-8")

        db_path = root / "suite.db"
        with ItemStore.open(str(db_path)) as db:
            record_user_scan(db, "x", "alice", "ok", day=today_key)
            record_user_scan(db, "x", "bob", "ok", day=today_key)
            record_user_scan(
                db, "x", "carol", "error", reason="timeout", day=today_key
            )

        lock_path = root / "tiktok.lock"
        bins = {"recorder": "/bin/echo", "archiver": "/bin/echo"}
        allowed = frozenset([111, 222])

        state = BotState(root / "state")
        up_daily = {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "from": {"id": 111},
                "chat": {"id": 111},
                "text": "/daily",
                "date": int(t_2030),
            },
        }
        api_before = FakeBotAPI([[up_daily]])
        _run_passes(
            api_before,
            state,
            allowed,
            lock_path,
            bins,
            cfg_dir,
            db_path,
            t_2030,
        )
        ok(
            len(api_before.sent) == 1 and api_before.sent[0][0] == 111,
            "daily loop: /daily before 21:00 replies only to requester",
        )
        reply_text = api_before.sent[0][1]
        ok(
            f"Archiver update ({today_key})" in reply_text
            and "X: 2/3 users updated" in reply_text
            and "updated: @alice, @bob" in reply_text
            and "1 user failed to update: @carol" in reply_text,
            "daily loop: /daily reply contains expected summary lines",
        )
        ok(
            state.get_daily_report_date() is None,
            "daily loop: automatic broadcast did not fire at 20:30",
        )

        state.set_report(111, 888)
        api_2115 = FakeBotAPI()
        _run_passes(
            api_2115,
            state,
            allowed,
            lock_path,
            bins,
            cfg_dir,
            db_path,
            t_2115,
        )
        ok(
            {chat for chat, _ in api_2115.sent} == {111, 222}
            and len(api_2115.sent) == 2,
            "daily loop: 21:15 broadcast sent to all allowed chats",
        )
        ok(
            all(
                f"Archiver update ({today_key})" in txt
                and "X: 2/3 users updated" in txt
                for _, txt in api_2115.sent
            ),
            "daily loop: 21:15 broadcast carries daily report text",
        )
        tracked = {(c, m) for c, m, _ in state.due(t_2115, 0.0)}
        ok(
            len(api_2115.sent_ids) == 2
            and set(api_2115.sent_ids).issubset(tracked),
            "daily loop: 21:15 broadcast messages tracked in state",
        )
        ok(
            state.get_report(111) == 888,
            "daily loop: daily broadcast does not overwrite state.get_report",
        )
        ok(
            state.get_daily_report_date() == today_key,
            "daily loop: daily_report_date set to today_key",
        )

        api_2200 = FakeBotAPI()
        _run_passes(
            api_2200,
            state,
            allowed,
            lock_path,
            bins,
            cfg_dir,
            db_path,
            t_2200,
        )
        ok(
            api_2200.sent == [],
            "daily loop: 22:00 same day does not double-send",
        )

        state_retry = BotState(root / "state_retry")
        api_retry = FakeBotAPI(fail_counts={222: 2})
        _run_passes(
            api_retry,
            state_retry,
            allowed,
            lock_path,
            bins,
            cfg_dir,
            db_path,
            t_2115,
            n_passes=loop.BROADCAST_TRIES,
        )
        ok(
            api_retry.attempts.get(111) == 1
            and api_retry.attempts.get(222) == 3,
            "daily loop: transient failure retried only failed chat across passes",
        )
        ok(
            {chat for chat, _ in api_retry.sent} == {111, 222}
            and len(api_retry.sent) == 2,
            "daily loop: both chats eventually received daily report",
        )
        ok(
            state_retry.get_daily_report_date() == today_key,
            "daily loop: daily_report_date set after retry succeeds",
        )

        state_giveup = BotState(root / "state_giveup")
        api_giveup = FakeBotAPI(fail_counts={222: 99})
        _run_passes(
            api_giveup,
            state_giveup,
            allowed,
            lock_path,
            bins,
            cfg_dir,
            db_path,
            t_2115,
            n_passes=loop.BROADCAST_TRIES + 2,
        )
        ok(
            api_giveup.attempts.get(111) == 1
            and api_giveup.attempts.get(222) == loop.BROADCAST_TRIES,
            "daily loop: persistent failure stops after BROADCAST_TRIES",
        )


def test_send_daily_report_once() -> None:
    from ops import cli as ops_cli

    class FakeBotAPI:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str]] = []
            self.next_id = 400

        def send_message(self, chat_id: int, text: str) -> int:
            if chat_id == 202:
                raise TelegramError("send failed for 202")
            self.next_id += 1
            self.sent.append((chat_id, text))
            return self.next_id

    ts = 1794715200.0
    day = "2026-11-14"

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg_dir = root / "cfg"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.toml").write_text(
            '[platform.x]\nusers = ["alice", "bob"]\n',
            encoding="utf-8",
        )
        (cfg_dir / ".env").write_text("ENABLED_PLATFORMS=x\n", encoding="utf-8")

        db_path = root / "suite.db"
        with ItemStore.open(str(db_path)) as db:
            record_user_scan(db, "x", "alice", "ok", day=day)

        state = BotState(root / "state")
        api = FakeBotAPI()
        text, failed = loop.send_daily_report_once(
            api,  # type: ignore
            state,
            allowed=frozenset({101, 202}),
            config_dir=cfg_dir,
            db_path=db_path,
            day=day,
            clock=lambda: ts,
        )

        ok(
            failed == frozenset({202}),
            "send_daily_report_once: failed contains 202",
        )
        ok(
            len(api.sent) == 1
            and api.sent[0][0] == 101
            and api.sent[0][1] == text
            and "x" in api.sent[0][1].lower()
            and "alice" in api.sent[0][1],
            "send_daily_report_once: 101 received summary for x/alice",
        )
        due_entries = state.due(
            ts + loop.DELETE_AFTER_S + 1, loop.DELETE_AFTER_S
        )
        ok(
            any(c == 101 and m == 401 for c, m, _ in due_entries),
            "send_daily_report_once: 101 message tracked for deletion",
        )
        ok(
            state.get_daily_report_date() is None,
            "send_daily_report_once: daily_report_date remains None",
        )

    parsed = ops_cli._build_parser().parse_args(
        ["bot", "--send-daily", "--day", "2026-11-14"]
    )
    ok(
        parsed.send_daily is True and parsed.day == "2026-11-14",
        "ops cli: bot --send-daily --day parses flags",
    )


def test_broadcast_end_replaces_start() -> None:
    class FakeAPI:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str]] = []
            self.deleted: list[tuple[int, int]] = []
            self._next_id = 200

        def send_message(self, chat_id: int, text: str) -> int:
            self._next_id += 1
            self.sent.append((chat_id, text))
            return self._next_id

        def delete_message(self, chat_id: int, message_id: int) -> None:
            self.deleted.append((chat_id, message_id))

    with tempfile.TemporaryDirectory() as td:
        state = BotState(Path(td))
        api = FakeAPI()
        chats = frozenset({777})
        clock = lambda: 1000.0

        failed1 = loop._broadcast(api, state, chats, "alice", None, clock)
        ok(failed1 == frozenset(), "broadcast replace: start alice returns empty")
        ok(state.get_report(777) == 201, "broadcast replace: start alice report == 201")
        ok(api.deleted == [], "broadcast replace: start alice deletes nothing")

        failed2 = loop._broadcast(api, state, chats, None, "alice", clock)
        ok(failed2 == frozenset(), "broadcast replace: end alice returns empty")
        ok((777, 201) in api.deleted, "broadcast replace: end alice deletes 201")
        ok(state.get_report(777) == 202, "broadcast replace: end alice report == 202")

        failed3 = loop._broadcast(api, state, chats, "bob", None, clock)
        ok(failed3 == frozenset(), "broadcast replace: start bob returns empty")
        ok((777, 202) in api.deleted, "broadcast replace: start bob deletes 202")
        ok(state.get_report(777) == 203, "broadcast replace: start bob report == 203")
        ok(
            api.deleted == [(777, 201), (777, 202)],
            "broadcast replace: deleted matches [(777, 201), (777, 202)]",
        )


def test_start_record_persists_log() -> None:
    with tempfile.TemporaryDirectory() as td:
        log_dir = Path(td) / "record"

        proc, f = commands.start_record("/bin/echo", "alice", log_dir)
        rc, out = commands.wait_record(proc, f)
        ok(rc == 0, "start_record: rc == 0 with log_dir")
        ok(out.startswith("=== "), "start_record: output starts with header")
        lines = out.splitlines()
        ok(
            bool(lines) and "'alice'" in lines[0],
            "start_record: header line contains 'alice'",
        )
        ok(
            out.endswith("record --user alice\n"),
            "start_record: output ends with command output",
        )
        log_file = log_dir / "alice.log"
        ok(
            log_file.read_text(encoding="utf-8") == out,
            "start_record: output persists in log file after close",
        )

        log_file.write_text("stale\n", encoding="utf-8")
        proc2, f2 = commands.start_record("/bin/echo", "alice", log_dir)
        rc2, _out2 = commands.wait_record(proc2, f2)
        ok(rc2 == 0, "start_record: rc == 0 on second run")
        ok(
            "stale" not in log_file.read_text(encoding="utf-8"),
            "start_record: second run replaces previous log file",
        )

        blocker = Path(td) / "blocker"
        blocker.write_text("x", encoding="utf-8")
        proc3, f3 = commands.start_record("/bin/echo", "alice", blocker / "sub")
        rc3, out3 = commands.wait_record(proc3, f3)
        ok(
            rc3 == 0 and out3 == "record --user alice\n",
            "start_record: unwritable log_dir falls back to TemporaryFile",
        )

        proc4, f4 = commands.start_record("/bin/echo", "alice")
        rc4, out4 = commands.wait_record(proc4, f4)
        ok(
            rc4 == 0 and out4 == "record --user alice\n",
            "start_record: wait_record output == 'record --user alice\\n' when omitted",
        )


def test_service_stop_keeps_enabled() -> None:
    if sys.platform == "darwin":
        print("skip: core.platform.service checks on macOS")
        return

    orig_systemd_user = service._SYSTEMD_USER
    orig_run = service.subprocess.run
    calls: list[list[str]] = []
    next_result = subprocess.CompletedProcess([], 0, stdout="", stderr="")

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return next_result

    try:
        with tempfile.TemporaryDirectory() as td:
            service._SYSTEMD_USER = Path(td)
            service.subprocess.run = fake_run

            res_ok = service.stop("com.duy.recorder")
            ok(res_ok == (True, "stopped"), "service.stop: success returns (True, 'stopped')")
            ok(
                calls[-1] == ["systemctl", "--user", "stop", "com.duy.recorder.service"],
                "service.stop: runs systemctl --user stop",
            )
            ok(
                "disable" not in calls[-1] and "--now" not in calls[-1],
                "service.stop: omits disable and --now",
            )

            next_result = subprocess.CompletedProcess([], 1, stdout="", stderr="  unit failed \n")
            res_err = service.stop("com.duy.recorder")
            ok(res_err == (False, "unit failed"), "service.stop: failure returns stripped stderr")

            next_result = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            res_unload = service.unload("com.duy.recorder")
            ok(res_unload == (True, "unloaded"), "service.unload: success returns (True, 'unloaded')")
            ok(
                calls[-1] == ["systemctl", "--user", "disable", "--now", "com.duy.recorder.service"],
                "service.unload: still runs disable --now",
            )
    finally:
        service._SYSTEMD_USER = orig_systemd_user
        service.subprocess.run = orig_run


def test_unload_keep_enabled() -> None:
    orig_def_exists = ops.cli._service.definition_exists
    orig_stop = ops.cli._service.stop
    orig_unload = ops.cli._service.unload
    orig_fg_pid = ops.cli._health.foreground_pid
    orig_term_pid = ops.cli._procgroup.terminate_pid
    orig_flag = ops.cli._paths.recorder_suppress_reload_flag

    stop_calls: list[str] = []
    unload_calls: list[str] = []
    term_calls: list[int] = []
    fg_pid: int | None = None

    try:
        with tempfile.TemporaryDirectory() as td:
            flag_path = Path(td) / "suppress_reload"

            def fake_stop(label: str) -> tuple[bool, str]:
                stop_calls.append(label)
                return (True, "stopped")

            def fake_unload(label: str) -> tuple[bool, str]:
                unload_calls.append(label)
                return (True, "unloaded")

            def fake_term_pid(pid: int) -> bool:
                term_calls.append(pid)
                return True

            ops.cli._service.definition_exists = lambda label: True
            ops.cli._service.stop = fake_stop
            ops.cli._service.unload = fake_unload
            ops.cli._health.foreground_pid = lambda name: fg_pid
            ops.cli._procgroup.terminate_pid = fake_term_pid
            ops.cli._paths.recorder_suppress_reload_flag = lambda: flag_path

            rc1 = ops.cli.cmd_unload(argparse.Namespace(service="recorder", keep_enabled=True))
            ok(rc1 == 0, "unload keep_enabled: returns 0")
            ok(len(stop_calls) == 1 and unload_calls == [], "unload keep_enabled: calls only stop")
            ok(term_calls == [] and not flag_path.exists(), "unload keep_enabled: no fg pid skips flag/kill")

            stop_calls.clear()
            unload_calls.clear()
            rc2 = ops.cli.cmd_unload(argparse.Namespace(service="recorder"))
            ok(rc2 == 0, "unload default: returns 0")
            ok(len(unload_calls) == 1 and stop_calls == [], "unload default: calls only unload")

            stop_calls.clear()
            unload_calls.clear()
            fg_pid = 43210
            rc3 = ops.cli.cmd_unload(argparse.Namespace(service="recorder", keep_enabled=True))
            ok(rc3 == 0, "unload keep_enabled with pid: returns 0")
            ok(len(stop_calls) == 1 and unload_calls == [], "unload keep_enabled with pid: calls only stop")
            ok(term_calls == [43210], "unload keep_enabled with pid: terminates fg pid")
            ok(flag_path.exists(), "unload keep_enabled with pid: creates suppress reload flag")
    finally:
        ops.cli._service.definition_exists = orig_def_exists
        ops.cli._service.stop = orig_stop
        ops.cli._service.unload = orig_unload
        ops.cli._health.foreground_pid = orig_fg_pid
        ops.cli._procgroup.terminate_pid = orig_term_pid
        ops.cli._paths.recorder_suppress_reload_flag = orig_flag


def test_reload_recorder_if_killed() -> None:
    orig_run_cli = loop.commands.run_cli
    orig_fg_pid = loop.health.foreground_pid
    orig_flag = core.paths.recorder_suppress_reload_flag

    cli_calls: list[list[str]] = []
    fg_pid: int | None = None

    def fake_run_cli(argv: list[str]) -> tuple[int, str]:
        cli_calls.append(list(argv))
        return (0, "")

    try:
        with tempfile.TemporaryDirectory() as td:
            flag_path = Path(td) / "suppress_reload"
            loop.commands.run_cli = fake_run_cli
            loop.health.foreground_pid = lambda name: fg_pid
            core.paths.recorder_suppress_reload_flag = lambda: flag_path

            for rc in (0, 1, 3):
                loop._reload_recorder_if_killed(rc, "/x/ops")
            ok(cli_calls == [], "reload_recorder: rc 0, 1, 3 never load")

            loop._reload_recorder_if_killed(-9, "/x/ops")
            ok(
                cli_calls == [["/x/ops", "load", "recorder"]],
                "reload_recorder: rc -9 loads recorder once",
            )

            cli_calls.clear()
            loop._reload_recorder_if_killed(-9, None)
            ok(cli_calls == [], "reload_recorder: ops_bin=None does nothing")

            flag_path.touch()
            loop._reload_recorder_if_killed(-15, "/x/ops")
            ok(cli_calls == [], "reload_recorder: suppress flag blocks load")
            ok(not flag_path.exists(), "reload_recorder: suppress flag is removed")

            fg_pid = 99999
            loop._reload_recorder_if_killed(-9, "/x/ops")
            ok(cli_calls == [], "reload_recorder: live recorder pid skips load")
    finally:
        loop.commands.run_cli = orig_run_cli
        loop.health.foreground_pid = orig_fg_pid
        core.paths.recorder_suppress_reload_flag = orig_flag


def test_wait_record_thread_reloads_after_kill() -> None:
    orig_run_cli = loop.commands.run_cli
    orig_fg_pid = loop.health.foreground_pid
    orig_flag = core.paths.recorder_suppress_reload_flag

    events: list[tuple[str, Any]] = []

    class FakeAPI:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str]] = []

        def send_message(self, chat_id: int, text: str) -> int:
            self.sent.append((chat_id, text))
            events.append(("send", (chat_id, text)))
            return len(self.sent)

    def fake_run_cli(argv: list[str]) -> tuple[int, str]:
        events.append(("load", list(argv)))
        return (0, "")

    try:
        with tempfile.TemporaryDirectory() as td:
            flag_path = Path(td) / "suppress_reload"
            state_dir = Path(td) / "state"
            state_dir.mkdir()
            state = BotState(state_dir)
            api = FakeAPI()

            loop.commands.run_cli = fake_run_cli
            loop.health.foreground_pid = lambda name: None
            core.paths.recorder_suppress_reload_flag = lambda: flag_path

            log_file = open(Path(td) / "record.log", "w+b")
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            try:
                os.kill(proc.pid, signal.SIGKILL)
                loop._wait_record_thread(
                    api,
                    state,
                    proc,
                    log_file,
                    777,
                    "alice",
                    lambda: 1000.0,
                    ops_bin="/x/ops",
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                log_file.close()

            ok(len(api.sent) == 1, "wait_record_thread: sends one message")
            ok(
                "record failed (exit -9)" in api.sent[0][1],
                "wait_record_thread: message contains record failed (exit -9)",
            )
            ok(
                events == [("load", ["/x/ops", "load", "recorder"]), ("send", api.sent[0])],
                "wait_record_thread: load runs before Telegram message",
            )
    finally:
        loop.commands.run_cli = orig_run_cli
        loop.health.foreground_pid = orig_fg_pid
        core.paths.recorder_suppress_reload_flag = orig_flag


def main() -> int:
    print("ops.bot selftest")
    test_parse_command()
    test_run_cli()
    test_bot_state()
    test_telegram_api()
    test_loop_run()
    test_read_env_file()
    test_service_unit()
    test_parse_command_handles()
    test_read_env_file_export_and_comments()
    test_broadcast_retry()
    test_loop_broadcast_retry_nonblocking()
    test_broadcast_end_replaces_start()
    test_start_record_persists_log()
    test_service_stop_keeps_enabled()
    test_unload_keep_enabled()
    test_reload_recorder_if_killed()
    test_wait_record_thread_reloads_after_kill()
    test_usage_hint()
    test_daily_command_and_state()
    test_loop_daily_report()
    test_send_daily_report_once()
    print(f"\nALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

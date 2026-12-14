"""Unit tests for the image check in governed/adapter.py. Stdlib only, Python 3.9+.

Run: python3 -m unittest discover -s modules/container-instance/files -p 'test_*.py'

The label vectors in governed/fixture/labels.json are a copy of
examples/image-check/labels.json in Jaws-Platform/contract v0.19.0. Every
reader of the label must accept and reject the same values.
"""

import fcntl
import hashlib
import importlib.util
import json
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_GOVERNED = Path(__file__).resolve().parent.parent / "governed"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adapter = _load("governed_adapter", _GOVERNED / "adapter.py")
backend = _load("governed_fixture_backend", _GOVERNED / "fixture" / "backend.py")

VECTORS_SHA256 = "7332b83f54444af0bcf338622092606cfbc59316e3b12cfceecfc4d6d2b55917"
REPOSITORY = "111111111111.dkr.ecr.us-east-1.amazonaws.com/lichess-bot"
IMAGE = REPOSITORY + "@sha256:" + "b" * 64
LABEL = '["python","/opt/beacon_bot.py","smoke"]'
CONFIG = {
    "AWS_REGION": "us-east-1", "INSTANCE_ID": "i-0123456789abcdef0", "IMAGE_REPOSITORY": REPOSITORY,
    "BOT_NAME": "FixtureBot", "SECRET_PARAMETERS": "LICHESS_TOKEN=/fixture/token",
    "CONTAINER_ENV": "LICHESS_ENABLED=false", "LOG_GROUP": "/fixture/bot", "RECORDS_BUCKET": "fixture-records",
    "RECORDS_CONTAINER_PATH": "/opt/lichess-bot/game_records", "STOP_SIGNAL": "SIGINT",
    "STOP_POLL_SECONDS": "5", "DRAIN_SECONDS": "3300", "HEALTH_SECONDS": "90",
    "HEALTH_LOG_PATTERN": "Braveheart offline service ready",
}


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def host(**changes):
    with mock.patch.dict(os.environ):
        return adapter.Host(CONFIG | changes, records={}, journal=None)


class Label(unittest.TestCase):
    def test_contract_vectors(self):
        raw = (_GOVERNED / "fixture" / "labels.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), VECTORS_SHA256)
        vectors = json.loads(raw)
        self.assertTrue(vectors["accept"] and vectors["reject"])
        for case in vectors["accept"]:
            with self.subTest(accept=case["name"]):
                self.assertEqual(adapter.parse_label(case["label"]), case["argv"])
                self.assertEqual(adapter.checksum(case["label"].encode()), case["argv_sha256"])
        for case in vectors["reject"]:
            with self.subTest(reject=case["name"]), self.assertRaises(ValueError):
                adapter.parse_label(case["label"])

    def test_the_documents_pin_the_installed_files(self):
        pins = {
            "adapter.py": _GOVERNED / "adapter.py",
            "container-records-sync.py": _GOVERNED.parent / "files" / "container-records-sync.py",
        }
        expected = "printf '%s\\n' " + " ".join(
            f"'{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}'" for name, path in pins.items()
        ) + " | /usr/bin/sha256sum --check --status"
        for name in ("apply", "observe", "offline-smoke"):
            with self.subTest(document=name):
                commands = json.loads((_GOVERNED / f"{name}.json").read_text())["mainSteps"][0]["inputs"]["runCommand"]
                self.assertEqual(commands[:3], ["set -eu", "cd /opt/braveheart-governed/v3", expected])
                self.assertIn(" /opt/braveheart-governed/v3/adapter.py ", commands[3])


class Observe(unittest.TestCase):
    """What Observe adds for a stage engine: running time, and the outcome of one attempt."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.proc = Path(directory.name)
        (self.proc / "uptime").write_text("1000.50 1.00\n")
        (self.proc / "42").mkdir()
        # A process name may hold spaces and parentheses. Field 22 is the start time in clock ticks.
        (self.proc / "42" / "stat").write_text("42 (a b) c) S " + " ".join(["0"] * 18) + " 40000 7 8\n")
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.row_factory = sqlite3.Row
        self.journal = adapter.Journal(database)
        self.host = host()
        self.host.journal = self.journal
        self.current = {"id": "c-1", "revision": "rev-1", "attempt": "a-1", "image": IMAGE, "image_id": "sha256:1"}
        self.journal.claim("a-1", "", IMAGE)
        self.journal.finish("a-1", "ready", self.current)

    def container(self, **changes):
        return self.current | {"status": "running", "restart": "no", "network_mode": "none", "pid": 42} | changes

    def observe(self, attempt, **changes):
        with mock.patch.object(adapter, "actual", lambda: self.container(**changes)), \
                mock.patch.object(adapter, "PROC", self.proc), mock.patch.object(os, "sysconf", lambda _name: 100):
            return self.host.observe(attempt)

    def test_running_seconds(self):
        with mock.patch.object(os, "sysconf", lambda _name: 100):
            self.assertEqual(adapter.running_seconds(42, self.proc), 600)
            for gone in (43, 0, None):
                with self.subTest(pid=gone), self.assertRaises(adapter.Hold):
                    adapter.running_seconds(gone, self.proc)

    def test_outcome_names_the_attempt_that_was_asked_about(self):
        self.journal.claim("a-2", "rev-1", IMAGE)
        self.assertEqual([self.journal.outcome(name) for name in ("a-1", "a-2", "a-3")], ["ready", "open", "unknown"])

    def test_ready(self):
        report = self.observe("a-1")
        self.assertEqual(report, {"revision": "rev-1", "attempt": "a-1", "image": IMAGE, "state": "ready",
                                  "running_seconds": 600, "outcome": "ready"})
        self.assertEqual(self.observe("other")["outcome"], "unknown")

    def test_a_container_that_exits_while_it_is_read_is_uncertain(self):
        report = self.observe("a-1", pid=43)
        self.assertEqual((report["state"], report["revision"], report["running_seconds"]), ("uncertain", "", None))
        self.assertEqual(report["outcome"], "ready")

    def test_an_open_attempt_is_uncertain(self):
        self.journal.claim("a-2", "rev-1", IMAGE)
        report = self.observe("a-2")
        self.assertEqual((report["state"], report["running_seconds"], report["outcome"]), ("uncertain", None, "open"))
        self.assertEqual(self.observe("a-1")["outcome"], "ready")


class Details(unittest.TestCase):
    def test_keeps_one_object_as_written(self):
        written = b' {"n": 1e999, "big": 1' + b"0" * 5000 + b', "text": "a \\" b\\\\", "u": "\\ud800", "k": [1.50, -0]}\n'
        kept = adapter.compact_object(written)
        self.assertEqual(kept, '{"n":1e999,"big":1' + "0" * 5000 + ',"text":"a \\" b\\\\","u":"\\ud800","k":[1.50,-0]}')
        self.assertEqual(adapter.compact_object("{\"café\": \"é é\"}".encode()), "{\"café\":\"é é\"}")

    def test_refuses_anything_else(self):
        for name, written in {
            "empty": b"", "text": b"ready", "array": b"[1]", "string": b'"x"', "two objects": b"{}{}",
            "trailing text": b"{} x", "NaN": b'{"x": NaN}', "Infinity": b'{"x": -Infinity}',
            "invalid UTF-8": b'{"x": "\xff"}', "control character": b'{"x": "a\nb"}',
            "trailing comma": b'{"x": 1,}',
        }.items():
            with self.subTest(output=name):
                self.assertIsNone(adapter.compact_object(written))

    def test_deep_nesting_is_kept_or_dropped(self):
        # How deep Python reads depends on its version. Go, which reads the report, allows 10,000 levels.
        written = b'{"x": ' + b"[" * 3000 + b"]" * 3000 + b"}"
        self.assertLessEqual(len(written), adapter.OUTPUT_LIMIT)
        self.assertIn(adapter.compact_object(written), (None, written.replace(b" ", b"").decode()))

    def test_report_keeps_its_members_and_its_size(self):
        facts = {"state": "ready", "outcome": "pass", "attempt": "a", "image": IMAGE, "revision": "r",
                 "network_mode": "none"}
        check = {"schema": "jaws.check-result/1", "outcome": "passed"}
        fits = b'{"note": "' + b"x" * 6000 + b'"}'
        report = adapter.smoke_report(facts, check, fits, False)
        self.assertEqual(list(json.loads(report)), [*facts, "details", "check"])
        self.assertEqual(json.loads(report)["details"], {"note": "x" * 6000})
        self.assertNotIn("\n", report)
        for name, arguments in {
            "lost output": (facts, check, fits, True),
            "no run": (facts, check, None, False),
            "not an object": (facts, check, b"ready", False),
            "too large with these facts": (facts | {"revision": "r" * 1500}, check, fits, False),
        }.items():
            with self.subTest(report=name):
                report = adapter.smoke_report(*arguments)
                self.assertIsNone(json.loads(report)["details"])
                self.assertEqual(json.loads(report)["check"], check)
        largest = adapter.smoke_report(facts | {"revision": "r" * 1100}, check, b'{"note": "' + b"x" * 6100 + b'"}', False)
        self.assertLessEqual(len(largest.encode()) + 1, adapter.REPORT_LIMIT)

    def test_framed_output_is_bounded(self):
        def frame(kind, data):
            return bytes([kind, 0, 0, 0]) + len(data).to_bytes(4, "big") + data
        stream = frame(1, b"ab") + frame(2, b"ignored") + frame(1, b"") + frame(1, b"c" * 7000) + frame(1, b"d")
        for size in (1, 3, 8, len(stream)):
            with self.subTest(read_size=size):
                output = adapter.StandardOutput()
                for start in range(0, len(stream), size):
                    output.feed(stream[start:start + size])
                self.assertEqual(bytes(output.kept), b"ab" + b"c" * (adapter.OUTPUT_LIMIT - 2))
                self.assertTrue(output.lost)
        whole = adapter.StandardOutput()
        whole.feed(frame(1, b"x" * adapter.OUTPUT_LIMIT))
        self.assertFalse(whole.lost)


class Configuration(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual((host().check_seconds, host().fallback, host().offline), (45, {}, True))

    def test_time_limit_stays_inside_the_worker_wait(self):
        self.assertEqual(host(CHECK_SECONDS="55").check_seconds, 55)
        for value in ("44", "56", "0", "-45"):
            with self.subTest(seconds=value), self.assertRaises(adapter.Hold):
                host(CHECK_SECONDS=value)
        with self.assertRaises(ValueError):
            host(CHECK_SECONDS="45.5")

    def test_platform_names_are_reserved(self):
        for change in (
            {"CONTAINER_ENV": "LICHESS_ENABLED=false JAWS_CHECK=build"},
            {"SECRET_PARAMETERS": "LICHESS_TOKEN=/fixture/token JAWS_CHECK=/fixture/check"},
        ):
            with self.subTest(change=change), self.assertRaises(adapter.Hold):
                host(**change)

    def test_fallback_list(self):
        digest = "sha256:" + "a" * 64
        self.assertEqual(host(CHECK_FALLBACK=json.dumps({digest: LABEL})).fallback, {digest: LABEL})
        for name, value in {
            "not JSON": "{", "an array": "[]", "a tag": json.dumps({"latest": LABEL}),
            "a reference": json.dumps({REPOSITORY + "@" + digest: LABEL}),
            "a command array": json.dumps({digest: ["python"]}), "shell form": json.dumps({digest: "python smoke"}),
            "an empty command": json.dumps({digest: "[]"}),
        }.items():
            with self.subTest(fallback=name), self.assertRaises(adapter.Hold):
                host(CHECK_FALLBACK=value)


class Command(unittest.TestCase):
    def source(self, labels, fallback=None, image=IMAGE):
        target = host(CHECK_FALLBACK=json.dumps(fallback or {}))
        with mock.patch.object(adapter, "docker", return_value=json.dumps(labels)) as docker:
            check, argv = target.check_command(image, "sha256:" + "1" * 64)
        self.assertEqual(docker.call_args.args,
                         ("image", "inspect", "--format", "{{json .Config.Labels}}", "sha256:" + "1" * 64))
        self.assertEqual((check["schema"], check["context"]), ("jaws.check-result/1", "stage"))
        self.assertEqual((check["exit_code"], check["duration_ms"], check["details_sha256"]), (None, None, None))
        return check, argv

    def test_label(self):
        check, argv = self.source({adapter.CHECK_LABEL: LABEL, "other": "x"}, {IMAGE.partition("@")[2]: '["/legacy"]'})
        self.assertEqual(argv, ["python", "/opt/beacon_bot.py", "smoke"])
        self.assertEqual((check["label"], check["command_source"], check["argv_sha256"], check["reason"]),
                         (adapter.CHECK_LABEL, "label", sha(LABEL.encode()), None))

    def test_fallback_only_without_a_label(self):
        legacy = ' ["/legacy", "--offline"] '
        for labels in (None, {}, {"other": "x"}):
            with self.subTest(labels=labels):
                check, argv = self.source(labels, {IMAGE.partition("@")[2]: legacy})
                self.assertEqual(argv, ["/legacy", "--offline"])
                self.assertEqual((check["label"], check["command_source"], check["argv_sha256"], check["reason"]),
                                 (None, "host_fallback", sha(legacy.encode()), None))

    def test_missing_label(self):
        check, argv = self.source({"other": "x"}, {"sha256:" + "a" * 64: LABEL})
        self.assertIsNone(argv)
        self.assertEqual((check["label"], check["command_source"], check["argv_sha256"], check["outcome"], check["reason"]),
                         (adapter.CHECK_LABEL, None, None, "failed", "missing_label"))

    def test_a_malformed_label_never_falls_back(self):
        for value in ("", "python /opt/beacon_bot.py smoke", "[]"):
            with self.subTest(label=value):
                check, argv = self.source({adapter.CHECK_LABEL: value}, {IMAGE.partition("@")[2]: LABEL})
                self.assertIsNone(argv)
                self.assertEqual((check["command_source"], check["argv_sha256"], check["outcome"], check["reason"]),
                                 ("label", sha(value.encode()), "failed", "malformed_label"))


class Run(unittest.TestCase):
    """Runs real processes through the stand-in for the Docker Engine API."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.requests, self.listed, self.script = [], [], ""
        path = Path(self.directory.name) / "docker.sock"
        self.daemon = backend.Daemon(path, self.command, lambda _container: list(self.listed))
        threading.Thread(target=self.daemon.serve_forever, daemon=True).start()
        self.addCleanup(self.daemon.server_close)
        self.addCleanup(self.daemon.shutdown)
        self.addCleanup(self.stop_checks)
        patch = mock.patch.object(adapter, "DOCKER_SOCKET", str(path))
        patch.start()
        self.addCleanup(patch.stop)

    def command(self, container, body):
        self.requests.append((container, body))
        return [sys.executable, "-c", self.script]

    def stop_checks(self):
        for check in self.daemon.checks.values():
            if "proc" in check and check["proc"].poll() is None:
                os.killpg(check["proc"].pid, signal.SIGKILL)

    def run_check(self, script, budget=20):
        self.script = script
        return adapter.run_check("container/1", ["python", "/opt/check", "--offline"], budget)

    def test_passes_only_the_context(self):
        reason, code, elapsed, output, lost = self.run_check(
            "import os, sys; print(os.environ['JAWS_CHECK']); print('diagnosis', file=sys.stderr)")
        self.assertEqual((reason, code, output, lost), (None, 0, b"stage\n", False))
        self.assertGreaterEqual(elapsed, 0)
        self.assertEqual(self.requests, [("container%2F1", {
            "AttachStdin": False, "AttachStdout": True, "AttachStderr": False, "Tty": False,
            "Env": ["JAWS_CHECK=stage"], "Cmd": ["python", "/opt/check", "--offline"],
        })])

    def test_exit_code_is_the_verdict(self):
        self.assertEqual(self.run_check("import sys; print('{}'); sys.exit(3)")[:4], ("exit_nonzero", 3, mock.ANY, b"{}\n"))
        self.assertEqual(self.run_check("import os, signal; os.kill(os.getpid(), signal.SIGKILL)")[:2], ("exit_nonzero", 137))

    def test_output_is_read_to_the_limit_and_then_discarded(self):
        reason, code, _, output, lost = self.run_check("import sys; sys.stdout.write('x' * 500000)")
        self.assertEqual((reason, code, output, lost), (None, 0, b"x" * adapter.OUTPUT_LIMIT, True))

    def test_a_check_that_closes_its_output_still_decides_by_exit(self):
        reason, code, _, output, _ = self.run_check("import os, sys, time; print('a', flush=True); os.close(1); time.sleep(0.5); sys.exit(4)")
        self.assertEqual((reason, code, output), ("exit_nonzero", 4, b"a\n"))

    def test_timeout_ends_the_check_and_its_children(self):
        # The child holds a file lock for as long as it lives. The check reports once the lock is held.
        lock = str(Path(self.directory.name) / "lock")
        child = f"import fcntl, time\nlock = open({lock!r}, 'w')\nfcntl.flock(lock, fcntl.LOCK_EX)\ntime.sleep(600)\n"
        reason, code, elapsed, output, _ = self.run_check(
            "import fcntl, subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
            "while True:\n"
            "    try:\n"
            f"        with open({lock!r}, 'a') as probe:\n"
            "            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    except BlockingIOError:\n"
            "        break\n"
            "    time.sleep(0.02)\n"
            "print('started', flush=True)\ntime.sleep(600)\n", budget=3)
        self.assertEqual((reason, code, output), ("timeout", None, b"started\n"))
        self.assertTrue(3000 <= elapsed < 7000)
        self.assertEqual(next(iter(self.daemon.checks.values()))["proc"].returncode, -signal.SIGKILL)
        with open(lock, "a") as probe:
            for _ in range(100):
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.05)
            else:
                self.fail("the check's child is still running")

    def test_timeout_never_signals_a_process_docker_does_not_list(self):
        pids = Path(self.directory.name) / "pids"
        real = adapter.engine

        def unlisted(method, *parts, **kwargs):
            reply = real(method, *parts, **kwargs)
            return {"Titles": ["UID", "PID", "CMD"], "Processes": [["0", "1", "init"]]} if parts[-1] == "top" else reply

        with mock.patch.object(adapter, "engine", unlisted), self.assertRaises(adapter.Hold):
            self.run_check(f"import os, time; open({str(pids)!r}, 'w').write(str(os.getpid())); time.sleep(600)", budget=1)
        proc = next(iter(self.daemon.checks.values()))["proc"]
        self.assertEqual((proc.pid, proc.poll()), (int(pids.read_text()), None))

    def test_docker_refusals_hold(self):
        self.daemon.command = lambda _container, _body: (_ for _ in ()).throw(KeyError("no such container"))
        with self.assertRaises(adapter.Hold), mock.patch.object(self.daemon, "handle_error"):
            self.run_check("pass")
        with mock.patch.object(adapter, "DOCKER_SOCKET", self.directory.name + "/absent.sock"), self.assertRaises(adapter.Hold):
            self.run_check("pass")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the image check in governed/adapter.py. Stdlib only, Python 3.9+.

Run: python3 -m unittest discover -s modules/container-instance/files -p 'test_*.py'

The label vectors in governed/fixture/labels.json are a copy of
examples/image-check/labels.json in Jaws-Platform/contract v0.19.0. Every
reader of the label must accept and reject the same values.
"""

import contextlib
import fcntl
import functools
import hashlib
import importlib.util
import io
import itertools
import json
import os
import signal
import sqlite3
import subprocess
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

    def test_apply_requires_a_mode(self):
        document = json.loads((_GOVERNED / "apply.json").read_text())
        self.assertEqual(document["parameters"]["Mode"], {
            "type": "String", "interpolationType": "ENV_VAR", "allowedPattern": "^(deploy|restore)$"})
        self.assertTrue(document["mainSteps"][0]["inputs"]["runCommand"][3].endswith(' "${SSM_Mode:?Mode required}"'))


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


def digest(letter):
    return f"{REPOSITORY}@sha256:{letter * 64}"


OLD, NEW, BAD, OTHER = digest("a"), digest("b"), digest("c"), digest("d")


class Docker:
    """Stands in for adapter.command: one host, at most one container."""

    def __init__(self, never_ready=(), unlabeled=()):
        self.container, self.created, self.calls, self.local = None, [], [], set()
        self.numbers = itertools.count(1)
        self.never_ready, self.unlabeled = set(never_ready), set(unlabeled)

    def image_id(self, image):
        return sha(image.encode())

    def named(self, call):
        return [args for name, *args in self.calls if name == call]

    def __call__(self, *args, timeout=10, data=None):
        output = self.aws() if args[0] == "aws" else getattr(self, args[1])(*args[2:])
        return mock.Mock(stdout=(output or "").encode(), stderr=b"")

    def aws(self):
        return "token"

    def login(self, *_args):
        self.calls.append(("login",))

    def pull(self, _quiet, image):
        self.calls.append(("pull", image))
        self.local.add(image)

    def image(self, _inspect, _format, template, reference):
        known = {self.image_id(image): image for image in self.local}
        image = known.get(reference, reference)
        if image not in self.local:
            raise adapter.CommandRejected("no such image")
        if "Labels" in template:
            return json.dumps(None if image in self.unlabeled else {adapter.CHECK_LABEL: LABEL})
        return json.dumps(self.image_id(image))

    def ps(self, *_args):
        return self.container["id"] if self.container else ""

    def inspect(self):
        keys = ("id", "image", "image_id", "status", "restart", "revision", "attempt", "network_mode", "pid")
        return json.dumps([self.container[key] for key in keys])

    def create(self, *args):
        labels = dict(arg.split("=", 1) for arg in args if arg.startswith("braveheart."))
        image = args[-1]
        self.created.append(image)
        self.calls.append(("create", image))
        self.container = {
            "id": f"c-{next(self.numbers)}", "image": image, "image_id": self.image_id(image), "status": "created",
            "restart": "no", "revision": labels["braveheart.revision"], "attempt": labels["braveheart.attempt"],
            "network_mode": "none" if "--network" in args else "default", "pid": 0}

    def start(self, _container):
        self.container.update(status="running", pid=42)

    def logs(self, *_args):
        return "" if self.container["image"] in self.never_ready else CONFIG["HEALTH_LOG_PATTERN"]

    def kill(self, signal_option, container):
        assert signal_option == "--signal=SIGINT", "any other signal would cut a game off"
        self.calls.append(("kill", container))
        self.stop()

    def rm(self, container):
        assert self.container["id"] == container and self.container["status"] != "running"
        self.calls.append(("rm", container))
        self.container = None

    def stop(self, status="exited"):
        self.container.update(status=status, pid=0)


class Deploys(unittest.TestCase):
    """A host whose Docker, secrets and uploads are replaced, with a real journal on disk."""

    config = CONFIG

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.docker = Docker()
        for patch in (
            mock.patch.object(adapter, "command", lambda *args, **kwargs: self.command(*args, **kwargs)),
            mock.patch.object(adapter, "RECORDS", self.root / "records"),
            mock.patch.object(adapter, "RECORDS_STATE", self.root / "records-state"),
            mock.patch.object(adapter, "running_seconds", lambda pid: {42: 7}[pid]),
            mock.patch.object(adapter.Host, "environment", lambda _host: contextlib.nullcontext("env")),
            mock.patch.object(adapter.Host, "ship", lambda _host, final: self.docker.calls.append(("ship", final))),
            mock.patch.object(os, "chown"), mock.patch.object(time, "sleep"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def command(self, *args, **kwargs):
        if args[:3] == ("docker", "container", "inspect"):
            return mock.Mock(stdout=self.docker.inspect().encode())
        return self.docker(*args, **kwargs)

    @contextlib.contextmanager
    def host(self, module=adapter):
        with contextlib.closing(sqlite3.connect(self.root / "journal.sqlite3")) as database:
            database.row_factory = sqlite3.Row
            with mock.patch.dict(os.environ):
                yield module.Host(self.config, records={}, journal=module.Journal(database))

    def apply(self, attempt, expected, image, *mode):
        with self.host() as running, contextlib.redirect_stderr(io.StringIO()):
            return running.apply(attempt, expected, image, *mode)

    def observe(self, attempt="watch"):
        with self.host() as running:
            return running.observe(attempt)

    def seed(self, image=OLD):
        """Start from a running host, with nothing in the list of calls."""
        ready = self.apply("seed", None, image)
        self.assertEqual(ready["state"], "ready")
        self.docker.calls.clear()
        self.docker.created.clear()
        return ready


class Live(Deploys):
    """A stage that plays real games."""

    config = CONFIG | {"CONTAINER_ENV": "", "HEALTH_LOG_PATTERN": "awaiting challenges"}

    def setUp(self):
        super().setUp()
        self.log = "Welcome FixtureBot!\nYou're connected and awaiting challenges.\n"
        self.docker.logs = lambda *_args: self.log

    def test_readiness_needs_the_bot_to_be_signed_in(self):
        seed = self.seed()
        self.assertEqual(self.docker.container["network_mode"], "default")
        self.log = "You're connected and awaiting challenges.\n"
        self.assertEqual(self.apply("a-1", seed["revision"], NEW)["state"], "failed")
        self.assertEqual(self.observe()["state"], "stopped")

    def test_a_deploy_reads_no_check_label(self):
        seed = self.seed()
        self.docker.unlabeled = {OLD, NEW}
        self.assertEqual(self.apply("a-1", seed["revision"], NEW)["state"], "ready")


class CommandLine(Deploys):
    """What SSM sees: one JSON object, and an exit status."""

    def main(self, *args):
        output = io.StringIO()
        with mock.patch.object(adapter, "ROOT", self.root), mock.patch.object(sys, "argv", ["adapter.py", *args]), \
                mock.patch.object(adapter.runpy, "run_path", lambda _path: {"load_config": lambda _config: CONFIG}), \
                mock.patch.dict(os.environ), mock.patch.object(os, "umask"), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            status = adapter.main()
        return status, json.loads(output.getvalue() or "null")

    def test_observe_succeeds_in_every_state(self):
        self.assertEqual(self.main("observe", "watch")[1]["state"], "uncertain")
        seed = self.seed()
        for state in ("ready", "stopped"):
            with self.subTest(state=state):
                status, report = self.main("observe", "seed")
                self.assertEqual((status, report["state"], report["revision"]), (0, state, seed["revision"]))
            self.docker.stop()
        with (self.root / "adapter.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.main("observe", "seed"), (0, {
                "revision": "", "attempt": "", "image": "", "state": "busy", "running_seconds": None, "outcome": None}))

    def test_the_outcome_survives_a_docker_that_does_not_answer(self):
        self.seed()
        with mock.patch.object(self.docker, "ps", side_effect=adapter.Hold("docker ps failed")):
            status, report = self.main("observe", "seed")
        self.assertEqual((status, report["state"], report["running_seconds"], report["outcome"]),
                         (0, "uncertain", None, "ready"))

    def test_apply_succeeds_only_when_ready(self):
        seed = self.seed()
        self.docker.never_ready = {BAD}
        self.assertEqual(self.main("apply", "a-1", seed["revision"], NEW, "deploy")[0], 0)
        deployed = self.observe()
        self.assertEqual(self.main("apply", "a-2", deployed["revision"], BAD, "restore")[0], 1)
        self.assertEqual((self.observe()["state"], self.observe()["image"]), ("stopped", BAD))


class Stopped(Deploys):
    def test_an_exited_container_is_stopped(self):
        seed = self.seed()
        self.docker.stop()
        self.assertEqual(self.observe("seed"), seed | {"state": "stopped", "running_seconds": None, "outcome": "ready"})
        for status in ("created", "paused", "dead", "restarting"):
            with self.subTest(status=status):
                self.docker.stop(status)
                self.assertEqual(self.observe()["state"], "uncertain")
        self.docker.stop()
        container = self.docker.container
        for change in ({"id": "c-99"}, {"network_mode": "default"}, {"restart": "always"}):
            with self.subTest(change=change):
                self.docker.container = container | change
                self.assertEqual(self.observe()["state"], "uncertain")
        self.docker.container = None
        self.assertEqual(self.observe()["state"], "uncertain")

    def test_deploy_replaces_an_exited_container(self):
        seed = self.seed()
        self.docker.stop()
        deployed = self.apply("a-1", seed["revision"], NEW)
        self.assertEqual((deployed["state"], deployed["image"]), ("ready", NEW))
        self.assertEqual(self.docker.named("kill"), [])
        order = [call[0] for call in self.docker.calls]
        self.assertEqual(order, ["login", "pull", "ship", "rm", "create"])

    def test_deploy_from_stopped_does_not_start_the_previous_image(self):
        seed = self.seed()
        self.docker.stop()
        self.docker.never_ready = {BAD}
        failed = self.apply("a-1", seed["revision"], BAD)
        self.assertEqual((failed["state"], self.docker.created, self.docker.container), ("failed", [BAD], None))
        stopped = self.observe("a-1")
        self.assertEqual((stopped["state"], stopped["attempt"], stopped["image"], stopped["outcome"]),
                         ("stopped", "a-1", OLD, "failed"))
        self.assertNotIn(stopped["revision"], ("", seed["revision"]))
        self.assertEqual(failed, {key: stopped[key] for key in ("revision", "attempt", "image")} | {"state": "failed"})

    def test_a_rollback_is_named_after_its_attempt(self):
        seed = self.seed()
        self.docker.never_ready = {BAD}
        rolled_back = self.apply("a-1", seed["revision"], BAD)
        self.assertEqual((rolled_back["state"], rolled_back["attempt"], rolled_back["image"]),
                         ("rolled-back", "rollback-a-1", OLD))
        self.docker.stop()
        report = self.observe("a-1")
        self.assertEqual((report["state"], report["attempt"], report["outcome"]), ("stopped", "rollback-a-1", "rolled-back"))
        longest = "a" * 128
        name = self.apply("a-2", report["revision"], OLD)["revision"]
        self.assertTrue(adapter.LABEL.fullmatch(self.apply(longest, name, BAD)["attempt"]))

    def test_failed_rollback_leaves_a_stopped_host(self):
        seed = self.seed()
        self.docker.never_ready = {OLD, BAD}
        self.assertEqual(self.apply("a-1", seed["revision"], BAD)["state"], "failed")
        self.assertEqual(self.docker.created, [BAD, OLD])
        stopped = self.observe("a-1")
        self.assertEqual((stopped["state"], stopped["attempt"], stopped["image"]), ("stopped", "a-1", OLD))

    def test_a_stopped_host_without_a_container_can_be_deployed_to(self):
        seed = self.seed()
        self.docker.never_ready = {OLD, BAD}
        self.apply("a-1", seed["revision"], BAD)
        stopped = self.observe()
        deployed = self.apply("a-2", stopped["revision"], NEW)
        self.assertEqual((deployed["state"], self.observe("a-2")["state"]), ("ready", "ready"))
        self.docker.stop()
        self.docker.container["id"] = "c-99"
        self.assertEqual(self.observe()["state"], "uncertain")

    def test_a_container_that_appears_on_a_stopped_host_is_uncertain(self):
        seed = self.seed()
        self.docker.never_ready = {OLD, BAD}
        foreign = dict(self.docker.container)
        self.apply("a-1", seed["revision"], BAD)
        revision = self.observe()["revision"]
        self.docker.container = foreign
        self.assertEqual(self.observe()["state"], "uncertain")
        with self.assertRaises(adapter.Hold):
            self.apply("a-2", revision, NEW)

    def test_previous_image_is_not_pulled_from_stopped(self):
        seed = self.seed()
        self.docker.stop()
        self.apply("a-1", seed["revision"], NEW)
        self.assertEqual(self.docker.named("pull"), [[NEW]])
        self.docker.calls.clear()
        self.apply("a-2", self.observe()["revision"], OTHER)
        self.assertEqual(self.docker.named("pull"), [[OTHER], [NEW]])

    def test_a_wrong_revision_is_rejected_when_stopped(self):
        self.seed()
        self.docker.stop()
        before = self.observe()
        self.assertEqual(self.apply("a-1", "rev-other", NEW)["state"], "rejected")
        self.assertEqual((self.observe(), self.docker.calls), (before, []))

    def test_an_interrupted_deploy_from_stopped_stays_stopped_when_it_fails(self):
        seed = self.seed()
        self.docker.stop()
        self.docker.never_ready = {BAD}
        with mock.patch.object(adapter.Host, "launch", side_effect=adapter.Hold("interrupted")), \
                self.assertRaises(adapter.Hold):
            self.apply("a-1", seed["revision"], BAD)
        self.assertEqual(self.observe("a-1")["outcome"], "open")
        self.assertEqual(self.apply("a-1", seed["revision"], BAD)["state"], "failed")
        self.assertEqual(self.docker.created, [BAD])

    def test_a_failed_initialization_leaves_the_host_empty(self):
        self.docker.never_ready = {BAD}
        self.assertEqual(self.apply("seed", None, BAD)["state"], "failed")
        self.assertEqual(self.observe()["state"], "uncertain")
        self.assertEqual(self.apply("again", None, OLD)["state"], "ready")

    def version2(self):
        try:
            source = subprocess.run(["git", "show", "v0.4.0:./governed/adapter.py"], cwd=_GOVERNED.parent,
                                    check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            if os.environ.get("CI"):
                raise
            self.skipTest("needs git and the v0.4.0 tag")
        path = self.root / "version2.py"
        path.write_bytes(source.stdout)
        module = _load("governed_adapter_v2", path)
        for patch in (mock.patch.object(module, "command", self.command),
                      mock.patch.object(module, "RECORDS", self.root / "records"),
                      mock.patch.object(module.Host, "environment", lambda _host: contextlib.nullcontext("env")),
                      mock.patch.object(module.Host, "ship", lambda _host, final: None)):
            patch.start()
            self.addCleanup(patch.stop)
        return module

    def test_version_2_reads_a_stopped_host_as_uncertain(self):
        version2 = self.version2()

        def crashed(seed):
            self.docker.stop()

        def failed_rollback(seed):
            self.docker.never_ready = {OLD, BAD}
            self.apply("a-1", seed["revision"], BAD)

        def failed_restore(seed):
            self.docker.never_ready = {BAD}
            self.apply("a-1", seed["revision"], BAD, "restore")

        for end in (crashed, failed_rollback, failed_restore):
            with self.subTest(end=end.__name__):
                (self.root / "journal.sqlite3").unlink(missing_ok=True)
                self.docker = Docker()
                end(self.seed())
                stopped = self.observe()
                self.assertEqual(stopped["state"], "stopped")
                self.docker.calls.clear()
                with self.host(version2) as old:
                    self.assertEqual(old.observe(), {"revision": "", "attempt": "", "image": "", "state": "uncertain"})
                    for expected in (stopped["revision"], None):
                        with self.assertRaises(version2.Hold):
                            old.apply("a-2", expected, NEW)
                self.assertEqual((self.observe(), self.docker.calls), (stopped, []))

    def test_version_2_cannot_finish_what_it_does_not_understand(self):
        """It would start a rejected image after a restore, or the old image on a host that was off."""
        version2 = self.version2()
        for case, mode, stopped in (("restore", "restore", False), ("deploy from stopped", "deploy", True)):
            for method in ("pull", "drain", "launch"):
                with self.subTest(case=case, interrupted=method):
                    (self.root / "journal.sqlite3").unlink(missing_ok=True)
                    self.docker = Docker()
                    seed = self.seed()
                    if stopped:
                        self.docker.stop()
                    self.docker.never_ready = {BAD}
                    inputs = ("a-1", seed["revision"], BAD)
                    with mock.patch.object(adapter.Host, method, side_effect=KeyboardInterrupt), \
                            self.assertRaises(KeyboardInterrupt):
                        self.apply(*inputs, mode)
                    before = self.docker.container and dict(self.docker.container)
                    self.docker.calls.clear()
                    with self.host(version2) as old, self.assertRaises((version2.Hold, TypeError)):
                        old.apply(*inputs)
                    self.assertEqual((self.docker.container, self.docker.calls), (before, []))
                    self.assertEqual(self.apply(*inputs, mode)["state"], "failed")
                    self.assertEqual((self.docker.created, self.observe()["state"]), ([BAD], "stopped"))

    def test_an_unfinished_game_does_not_block(self):
        records = _load("container_records_sync", _GOVERNED.parent / "files" / "container-records-sync.py")
        uploads = []
        functions = {name: getattr(records, name) for name in
                     ("Context", "stage_all", "MIN_AGE_SECONDS", "mark_shipped")}
        functions["upload"] = lambda *_args: uploads.append(
            sorted(path.name for path in (self.root / "records-state" / "outbox").rglob("*.pgn")))
        seed = self.seed()
        games = self.root / "records" / OLD.split("@")[1].replace(":", "-")
        text = '[Site "https://lichess.org/{}"]\n[UTCDate "2026.12.14"]\n[Result "{}"]\n\n1. e4\n'
        (games / "one - Aaaaaaa1.pgn").write_text(text.format("Aaaaaaa1", "*"))
        (games / "two - Aaaaaaa2.pgn").write_text(text.format("Aaaaaaa2", "1-0"))
        self.docker.stop()
        ship = functools.partial(adapter.flush_records, CONFIG, functions)
        with mock.patch.object(adapter.Host, "ship", lambda _host, final: ship(final)):
            self.assertEqual(self.apply("a-1", seed["revision"], NEW)["state"], "ready")
        self.assertEqual([len(names) for names in uploads], [1])
        self.assertIn("Aaaaaaa2", uploads[0][0])


class Restore(Deploys):
    def rejected(self):
        """A host that runs a new image which something later found wanting."""
        seed = self.seed()
        deployed = self.apply("a-1", seed["revision"], NEW)
        self.docker.calls.clear()
        self.docker.created.clear()
        return deployed

    def test_restore_replaces_the_rejected_image(self):
        deployed = self.rejected()
        restored = self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")
        self.assertEqual((restored["state"], restored["image"], restored["attempt"]), ("ready", OLD, "a-1-restore-1"))
        self.assertEqual(len(self.docker.named("kill")), 1)

    def test_failed_restore_never_starts_the_rejected_image(self):
        deployed = self.rejected()
        self.docker.never_ready = {OLD}
        failed = self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")
        self.assertEqual((failed["state"], self.docker.created, self.docker.container), ("failed", [OLD], None))
        stopped = self.observe("a-1-restore-1")
        self.assertEqual((stopped["state"], stopped["attempt"], stopped["image"], stopped["outcome"]),
                         ("stopped", "a-1-restore-1", OLD, "failed"))

    def test_a_failed_restore_can_be_tried_again(self):
        deployed = self.rejected()
        self.docker.never_ready = {OLD}
        self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")
        self.docker.never_ready = set()
        again = self.apply("a-1-restore-2", self.observe()["revision"], OLD, "restore")
        self.assertEqual((again["state"], again["image"]), ("ready", OLD))

    def test_restore_after_a_crash(self):
        deployed = self.rejected()
        self.docker.stop()
        restored = self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")
        self.assertEqual((restored["state"], self.docker.named("kill")), ("ready", []))

    def test_restore_uses_the_image_on_the_host(self):
        deployed = self.rejected()
        self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")
        self.assertEqual(self.docker.named("login") + self.docker.named("pull"), [])
        self.docker.local.discard(NEW)
        self.apply("a-2-restore-1", self.observe()["revision"], NEW, "restore")
        self.assertEqual((len(self.docker.named("login")), self.docker.named("pull")), (1, [[NEW]]))

    def test_restore_needs_no_check_label(self):
        deployed = self.rejected()
        self.docker.unlabeled = {OLD, OTHER}
        self.assertEqual(self.apply("a-2", deployed["revision"], OTHER)["state"], "failed")
        self.assertEqual(self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")["state"], "ready")

    def test_restore_that_cannot_start_changes_nothing(self):
        deployed = self.rejected()
        before = self.docker.container.copy()
        with mock.patch.object(adapter.Host, "environment", side_effect=adapter.Hold("missing secret")):
            failed = self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")
        self.assertEqual((failed["state"], self.docker.container, self.docker.calls), ("failed", before, []))
        self.assertEqual((self.observe()["state"], self.observe()["image"]), ("ready", NEW))

    def test_the_mode_belongs_to_the_attempt(self):
        deployed = self.rejected()
        restored = self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")
        stale = self.apply("a-1-restore-2", "rev-other", OLD, "restore")
        calls = list(self.docker.calls)
        self.assertEqual(self.apply("a-1-restore-1", deployed["revision"], OLD, "restore"), restored)
        self.assertEqual((stale["state"], self.apply("a-1-restore-2", "rev-other", OLD, "restore")), ("rejected", stale))
        for attempt, expected, image, mode in (
            ("a-1-restore-1", deployed["revision"], OLD, "deploy"), ("a-1-restore-2", "rev-other", OLD, "deploy"),
            ("a-1", self.observe()["revision"], NEW, "restore"),
        ):
            with self.subTest(attempt=attempt), self.assertRaisesRegex(adapter.Hold, "already binds different inputs"):
                self.apply(attempt, expected, image, mode)
        self.assertEqual(self.docker.calls, calls)

    def test_a_drain_that_is_interrupted_never_signals_twice(self):
        deployed = self.rejected()
        inputs = ("a-1-restore-1", deployed["revision"], OLD, "restore")
        with mock.patch.object(self.docker, "stop"):  # The bot is finishing a game.
            with mock.patch.object(time, "sleep", side_effect=adapter.Hold("interrupted")), \
                    self.assertRaisesRegex(adapter.Hold, "interrupted"):
                self.apply(*inputs)
        self.assertEqual(self.docker.container["status"], "running")
        with mock.patch.object(time, "sleep", lambda _seconds: self.docker.container["image"] == NEW and self.docker.stop()):
            self.assertEqual(self.apply(*inputs)["state"], "ready")
        self.assertEqual(len(self.docker.named("kill")), 1)

    def test_a_signal_with_no_answer_is_never_sent_again(self):
        deployed = self.rejected()
        inputs = ("a-1-restore-1", deployed["revision"], OLD, "restore")

        def unanswered(_signal, container):
            self.docker.calls.append(("kill", container))
            raise adapter.Hold("docker kill failed (TimeoutExpired)")

        with mock.patch.object(self.docker, "kill", unanswered), self.assertRaisesRegex(adapter.Hold, "docker kill"):
            self.apply(*inputs)
        self.assertEqual(self.docker.container["status"], "running")
        with mock.patch.object(time, "sleep", lambda _seconds: self.docker.container["image"] == NEW and self.docker.stop()):
            self.assertEqual(self.apply(*inputs)["state"], "ready")
        self.assertEqual(len(self.docker.named("kill")), 1)

    def test_an_interrupted_restore_resumes_as_a_restore(self):
        real = adapter.Host.drain, adapter.Host.launch
        for phase in ("drain-old", "candidate", "drain-candidate"):
            with self.subTest(phase=phase):
                (self.root / "journal.sqlite3").unlink(missing_ok=True)
                self.docker = Docker()
                deployed = self.rejected()
                self.docker.never_ready = {OLD}

                def drain(this, attempt, name, wanted):
                    real[0](this, attempt, name, wanted)
                    if name == phase:
                        raise adapter.Hold("interrupted")

                def launch(this, wanted, env):
                    real[1](this, wanted, env)
                    raise adapter.Hold("interrupted")

                name, stand_in = ("launch", launch) if phase == "candidate" else ("drain", drain)
                with mock.patch.object(adapter.Host, name, stand_in), self.assertRaisesRegex(adapter.Hold, "interrupted"):
                    self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")
                self.assertEqual(self.observe("a-1-restore-1")["outcome"], "open")
                self.assertEqual(self.apply("a-1-restore-1", deployed["revision"], OLD, "restore")["state"], "failed")
                self.assertEqual((self.observe()["state"], self.observe()["image"]), ("stopped", OLD))
                self.assertNotIn(NEW, self.docker.created)
                killed = [container for container, in self.docker.named("kill")]
                self.assertEqual(len(killed), len(set(killed)))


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

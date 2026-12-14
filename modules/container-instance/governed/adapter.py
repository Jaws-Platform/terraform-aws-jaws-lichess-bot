#!/usr/bin/env python3
"""Braveheart singleton adapter for the JAWS Worker v0.1.0 host protocol."""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import runpy
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path

ROOT = Path("/var/lib/braveheart-governed")
CONFIG = Path("/etc/braveheart-governed/config.env")
RECORDS = ROOT / "records"
RECORDS_STATE = ROOT / "records-state"
NAME = "app"
PROC = Path("/proc")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
ECR = re.compile(r"[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/[a-z0-9]+(?:[._/-][a-z0-9]+)*")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
DOCKER_STATE = (
    "[{{json .Id}},{{json .Config.Image}},{{json .Image}},{{json .State.Status}},"
    '{{json .HostConfig.RestartPolicy.Name}},{{json (index .Config.Labels "braveheart.revision")}},'
    '{{json (index .Config.Labels "braveheart.attempt")}},{{json .HostConfig.NetworkMode}},{{json .State.Pid}}]'
)
# The image check. Contract docs/image-check.md specifies the label, the limits and the result.
CHECK_LABEL = "io.github.jaws-platform.check.v1"
CHECK_SECONDS = (45, 55)  # The Worker waits 65 seconds for the whole command.
OUTPUT_LIMIT = 6144
REPORT_LIMIT = 7680
DOCKER_SOCKET = "/var/run/docker.sock"


class Hold(Exception):
    """The host needs a retry or investigation before it can proceed."""


class CommandRejected(Hold):
    """A command returned a failure response, with no timeout."""


def revision():
    return "rev-" + uuid.uuid4().hex


def command(*args, timeout=10, data=None):
    try:
        return subprocess.run(args, input=data, check=True, capture_output=True, timeout=timeout)
    except (subprocess.SubprocessError, OSError) as exc:
        # AWS errors and container logs can contain private details.
        operation = " ".join(args[:2])
        error = CommandRejected if isinstance(exc, subprocess.CalledProcessError) else Hold
        raise error(f"{operation} failed ({type(exc).__name__})") from None


def docker(*args, **kwargs):
    return command("docker", *args, **kwargs).stdout.decode().strip()


def checksum(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def parse_label(value):
    """Return the exec-form command in a check label value, or raise ValueError."""
    if len(value.encode(errors="surrogatepass")) > 512:
        raise ValueError("longer than 512 bytes")
    try:
        argv = json.loads(value)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    if type(argv) is not list or not 1 <= len(argv) <= 16:
        raise ValueError("expected an array of 1 to 16 strings")
    if not all(type(arg) is str and arg and all(" " <= c <= "~" for c in arg) for arg in argv):
        raise ValueError("expected nonempty strings of printable ASCII")
    return argv


def check_fallback(raw):
    """Read the host's commands for images that were released before they had a label."""
    try:
        entries = json.loads(raw or "{}")
        if type(entries) is not dict or not all(
            DIGEST.fullmatch(digest) and type(value) is str and parse_label(value)
            for digest, value in entries.items()
        ):
            raise ValueError
    except (ValueError, RecursionError):
        raise Hold("CHECK_FALLBACK must map image digests to check label values") from None
    return entries


def compact_object(output):
    """Return output as one compact JSON object, or None. Strings and numbers keep their bytes."""
    def refuse(_constant):
        raise ValueError
    try:
        text = output.decode().strip()
        # Leaving numbers as text avoids float overflow and Python's integer digit limit.
        if type(json.loads(text, parse_float=str, parse_int=str, parse_constant=refuse)) is not dict:
            return None
    except (ValueError, RecursionError):
        return None
    kept, quoted, escaped = [], False, False
    for char in text:
        if quoted:
            kept.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
            kept.append(char)
        elif char not in " \t\r\n":
            kept.append(char)
    return "".join(kept)


def smoke_report(facts, check, output, lost):
    """Write the report on one line. Project output is kept only while the report stays small."""
    def encode(value):
        return json.dumps(value, separators=(",", ":"))
    details = None if output is None or lost else compact_object(output)
    for kept in (details, None):
        report = f'{encode(facts)[:-1]},"details":{kept or "null"},"check":{encode(check)}}}'
        if kept is None or len(report.encode()) + 1 <= REPORT_LIMIT:
            return report


class Engine(http.client.HTTPConnection):
    """The local Docker Engine API. Unlike the CLI, it names the process of an exec."""

    def __init__(self):
        super().__init__("docker", timeout=10)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(DOCKER_SOCKET)


def engine_path(*parts):
    return "/" + "/".join(urllib.parse.quote(part, safe="") for part in parts)


def engine(method, *parts, body=None, status=200):
    connection = Engine()
    try:
        connection.request(method, engine_path(*parts), None if body is None else json.dumps(body),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != status:
            raise Hold(f"Docker {method} {parts[-1]} returned HTTP {response.status}")
        reply = json.loads(response.read())
        if type(reply) is not dict:
            raise ValueError
        return reply
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise Hold(f"Docker {method} {parts[-1]} failed ({type(exc).__name__})") from None
    finally:
        connection.close()


def attach(check):
    """Start an exec. Return the socket that carries its output and any bytes already read."""
    body = b'{"Detach":false,"Tty":false}'
    # Asking for an upgrade makes Docker hand over the connection. Without it, a
    # daemon may send the output with a chunked transfer encoding and keep the connection open.
    request = (f"POST {engine_path('exec', check, 'start')} HTTP/1.1\r\nHost: docker\r\n"
               "Connection: Upgrade\r\nUpgrade: tcp\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body
    stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        stream.settimeout(10)
        stream.connect(DOCKER_SOCKET)
        stream.sendall(request)
        reply = b""
        while b"\r\n\r\n" not in reply:
            more = stream.recv(4096)
            if not more or len(reply) > 16384:
                raise Hold("Docker did not attach to the check")
            reply += more
        head, _, rest = reply.partition(b"\r\n\r\n")
        # The frames follow these headers unencoded, until Docker closes the connection.
        if not re.match(rb"HTTP/1\.[01] (101|200) ", head) or b"transfer-encoding" in head.lower():
            raise Hold("Docker did not attach to the check")
        return stream, rest
    except OSError as exc:
        stream.close()
        raise Hold(f"Docker POST start failed ({type(exc).__name__})") from None
    except BaseException:
        stream.close()
        raise


class StandardOutput:
    """The first OUTPUT_LIMIT bytes of standard output in Docker's framed stream."""

    def __init__(self):
        self.kept, self.lost = bytearray(), False
        self.header, self.kind, self.left = b"", 0, 0

    def feed(self, chunk):
        while chunk:
            if not self.left:
                # A frame starts with a stream number, three zero bytes and a length.
                need = 8 - len(self.header)
                self.header, chunk = self.header + chunk[:need], chunk[need:]
                if len(self.header) == 8:
                    self.kind, self.left = self.header[0], int.from_bytes(self.header[4:], "big")
                    self.header = b""
                continue
            part, chunk = chunk[:self.left], chunk[self.left:]
            self.left -= len(part)
            if self.kind == 1:
                room = OUTPUT_LIMIT - len(self.kept)
                self.kept += part[:room]
                self.lost = self.lost or len(part) > room


def run_check(container, argv, budget):
    """Run a check in the container.

    Returns the failure reason or None, the exit code, the duration in
    milliseconds, the first OUTPUT_LIMIT bytes of standard output and whether
    any output was lost.
    """
    check = engine("POST", "containers", container, "exec", status=201, body={
        "AttachStdin": False, "AttachStdout": True, "AttachStderr": False, "Tty": False,
        "Env": ["JAWS_CHECK=stage"], "Cmd": argv,
    }).get("Id")
    if type(check) is not str or not check:
        raise Hold("Docker did not name the check")
    began = time.monotonic()
    deadline = began + budget
    stream, chunk = attach(check)
    output = StandardOutput()
    try:
        while True:
            output.feed(chunk)
            stream.settimeout(max(deadline - time.monotonic(), 0.001))
            chunk = stream.recv(65536)
            if not chunk:
                break
    except socket.timeout:
        pass
    except OSError:
        output.lost = True  # The exit code is still the verdict.
    finally:
        stream.close()
    while True:
        state = engine("GET", "exec", check, "json")
        elapsed = int((time.monotonic() - began) * 1000)
        code = state.get("ExitCode")
        if state.get("Running") is False and type(code) is int:
            return ("exit_nonzero" if code else None), code, elapsed, bytes(output.kept), output.lost
        if time.monotonic() >= deadline:
            if state.get("Running") is not True:
                raise Hold("Docker did not report how the check ended")
            end_check(container, check, state.get("Pid"))
            return "timeout", None, elapsed, bytes(output.kept), output.lost
        time.sleep(0.05)


def end_check(container, check, pid):
    """End a check that outlived its time limit: its whole process group, as this host sees it."""
    listed = engine("GET", "containers", container, "top")
    try:
        column = listed["Titles"].index("PID")
        inside = type(pid) is int and pid > 1 and str(pid) in [row[column] for row in listed["Processes"]]
    except (KeyError, ValueError, TypeError, IndexError):
        raise Hold("Docker did not list the container's processes") from None
    if inside:
        try:
            # Docker starts an exec as the leader of its own session, so the group is the check.
            (os.killpg if os.getpgid(pid) == pid else os.kill)(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for _ in range(40):
        if engine("GET", "exec", check, "json").get("Running") is False:
            return
        time.sleep(0.05)
    raise Hold("the check is still running after its time limit")


def actual():
    ids = docker("ps", "-aq", "--no-trunc", "--filter", f"name=^/{NAME}$", timeout=5).splitlines()
    if not ids:
        return None
    if len(ids) != 1:
        raise Hold("container name is ambiguous")
    raw = docker("container", "inspect", "--format", DOCKER_STATE, ids[0], timeout=5)
    return dict(zip(
        ("id", "image", "image_id", "status", "restart", "revision", "attempt", "network_mode", "pid"),
        json.loads(raw),
    ))


def matches(container, wanted):
    return container is not None and container["restart"] == "no" and all(
        container.get(key) == value for key, value in wanted.items()
    )


def observation(state, current=None):
    current = current or {}
    return {key: current.get(key, "") for key in ("revision", "attempt", "image")} | {"state": state}


def rollback_of(attempt):
    """Name the host's own way back after its attempt, so that the Worker can recognise it."""
    name = "rollback-" + attempt
    return name if LABEL.fullmatch(name) else "rollback-" + uuid.uuid4().hex


def stopped_record(revision, attempt, source):
    """What the journal keeps when a change ends with nothing running.

    The revision is that of the last container, and the image is the one to go back to.
    Version 2 finds no container that matches this, so it reports uncertainty.
    """
    return {"revision": revision, "attempt": attempt, "image": source["image"], "image_id": source["image_id"],
            "id": "", "stopped": True}


# Observe's own members when it could not read the journal.
UNREAD = {"running_seconds": None, "outcome": None}


def running_seconds(pid, proc=None):
    """How long a container's main process has run.

    Both numbers come from the kernel's clock, which starts at boot. Docker's StartedAt
    is wall-clock time, so correcting the host's clock would look like a restart.
    """
    proc = proc or PROC
    try:
        # The process name is in parentheses and may contain any character.
        fields = (proc / str(int(pid)) / "stat").read_text().rpartition(") ")[2].split()
        started = int(fields[19]) / os.sysconf("SC_CLK_TCK")
        return max(0, int(float((proc / "uptime").read_text().split()[0]) - started))
    except (OSError, ValueError, TypeError, IndexError):
        raise Hold("the container's process could not be read") from None


def flush_records(config, records, final):
    # Use the V1 PGN parser, archive layout, outbox and ordered PGN/metadata upload.
    ctx = records["Context"](config["IMAGE_REPOSITORY"], config["BOT_NAME"], config["INSTANCE_ID"])
    counts = records["stage_all"](
        RECORDS, RECORDS_STATE, ctx, time.time(),
        min_age_seconds=0 if final else records["MIN_AGE_SECONDS"],
    )
    if counts["unparseable"]:
        raise Hold("completed game cannot be placed in the archive")
    outbox, shipped = RECORDS_STATE / "outbox", RECORDS_STATE / "shipped"
    pending = {path.relative_to(outbox / "pgn").with_suffix("") for path in (outbox / "pgn").rglob("*.pgn")}
    pending.update(path.relative_to(outbox / "meta").with_suffix("") for path in (outbox / "meta").rglob("*.json"))
    for stem in sorted(pending):
        pgn = Path("pgn") / stem.with_suffix(".pgn")
        meta = Path("meta") / stem.with_suffix(".json")
        pgn_data = ((outbox if (outbox / pgn).exists() else shipped) / pgn).read_bytes()
        meta_path = (outbox if (outbox / meta).exists() else shipped) / meta
        sidecar = json.loads(meta_path.read_text())
        digest = sidecar["engine_version"].replace("sha256-", "sha256:", 1)
        if not DIGEST.fullmatch(digest) or sidecar["sha256"] != hashlib.sha256(pgn_data).hexdigest():
            raise Hold("invalid digest or checksum in the records outbox")
        image = f"{ctx.image_repository}@{digest}"
        if sidecar["image"] != image:
            if meta_path != outbox / meta:
                raise Hold("shipped metadata has unexpected image provenance")
            sidecar["image"] = image
            # The V1 uploader only sees the renamed file, including after a retry.
            # Keep the temporary file outside its outbox trees.
            with tempfile.NamedTemporaryFile(mode="w", dir=RECORDS_STATE, delete=False) as tmp:
                temporary = Path(tmp.name)
                json.dump(sidecar, tmp, sort_keys=True, ensure_ascii=False)
                tmp.write("\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            temporary.replace(meta_path)
    # Keep the V1 one-way upload and retain local source PGNs after shipping.
    records["upload"](RECORDS_STATE, config["RECORDS_BUCKET"], config.get("RECORDS_PREFIX", "records/"))
    records["mark_shipped"](RECORDS_STATE)


VERSION_3 = "v3:"


class Journal:
    def __init__(self, db):
        self.db = db
        db.execute("PRAGMA synchronous=FULL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS current (singleton INTEGER PRIMARY KEY CHECK (singleton=1), value TEXT);
            CREATE TABLE IF NOT EXISTS attempts (
                attempt TEXT PRIMARY KEY, expected TEXT NOT NULL, image TEXT NOT NULL,
                phase TEXT NOT NULL, candidate TEXT, outcome TEXT
            );
            -- Version 2 shares this file and inserts into attempts by position, so its columns are fixed.
            CREATE TABLE IF NOT EXISTS plans (
                attempt TEXT PRIMARY KEY, mode TEXT NOT NULL, stopped INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_attempt ON attempts ((1)) WHERE outcome IS NULL;
        """)

    def current(self):
        row = self.db.execute("SELECT value FROM current").fetchone()
        return json.loads(row[0]) if row else None

    def pending(self):
        return self.db.execute("SELECT attempt FROM attempts WHERE outcome IS NULL").fetchone()

    def attempt(self, attempt):
        return self.db.execute("SELECT * FROM attempts WHERE attempt=?", (attempt,)).fetchone()

    def outcome(self, attempt):
        row = self.attempt(attempt)
        if row is None:
            return "unknown"
        return "open" if row["outcome"] is None else json.loads(row["outcome"])["state"]

    def plan(self, attempt):
        """Return an attempt's mode, and whether the host was stopped when it began."""
        row = self.db.execute("SELECT mode, stopped FROM plans WHERE attempt=?", (attempt,)).fetchone()
        return (row["mode"], bool(row["stopped"])) if row else ("deploy", False)

    def stored(self, attempt, phase):
        """Version 2 would finish a restore, or a deploy from a stopped host, by starting an image that
        must stay off. It holds at a phase it does not know, so those attempts store a name of their own.
        """
        return phase if self.plan(attempt) == ("deploy", False) else VERSION_3 + phase

    def phase(self, attempt):
        phase = self.attempt(attempt)["phase"]
        return phase[len(VERSION_3):] if phase.startswith(VERSION_3) else phase

    def claim(self, attempt, expected, image, mode="deploy", stopped=False):
        with self.db:
            self.db.execute("INSERT INTO plans VALUES (?, ?, ?)", (attempt, mode, stopped))
            self.db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, NULL, NULL)",
                            (attempt, expected, image, self.stored(attempt, "prepare")))

    def reject(self, attempt, expected, image, mode, current):
        receipt = observation("rejected", current)
        with self.db:
            self.db.execute("INSERT INTO plans VALUES (?, ?, 0)", (attempt, mode))
            self.db.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, 'rejected', NULL, ?)",
                (attempt, expected, image, json.dumps(receipt)),
            )
        return receipt

    def move(self, attempt, phase, candidate=None):
        with self.db:
            self.db.execute(
                "UPDATE attempts SET phase=?, candidate=coalesce(?, candidate) WHERE attempt=?",
                (self.stored(attempt, phase), json.dumps(candidate) if candidate else None, attempt),
            )

    def finish(self, attempt, status, current):
        receipt = observation(status, current)
        with self.db:
            self.db.execute("UPDATE attempts SET outcome=? WHERE attempt=?", (json.dumps(receipt), attempt))
            self.db.execute("REPLACE INTO current VALUES (1, ?)", (json.dumps(current),))
        return receipt


class Host:
    def __init__(self, config, records, journal):
        self.config = config
        self.records = records
        self.journal = journal
        self.repository = config["IMAGE_REPOSITORY"]
        self.bot = config["BOT_NAME"]
        self.stop_signal = config["STOP_SIGNAL"]
        self.poll_seconds = float(config["STOP_POLL_SECONDS"])
        self.drain_seconds = int(config["DRAIN_SECONDS"])
        self.health_seconds = int(config["HEALTH_SECONDS"])
        self.ready_marker = config["HEALTH_LOG_PATTERN"]
        self.container_env = dict(shlex_pair(entry) for entry in config.get("CONTAINER_ENV", "").split())
        lichess_enabled = self.container_env.get("LICHESS_ENABLED", "true")
        if lichess_enabled not in ("true", "false"):
            raise Hold("LICHESS_ENABLED must be true or false")
        self.offline = lichess_enabled == "false"
        names = list(self.container_env)
        names += [shlex_pair(entry)[0] for entry in config.get("SECRET_PARAMETERS", "").split()]
        if any(name.startswith("JAWS_") for name in names):
            # JAWS_CHECK=build would put a deployed image into its build fixtures.
            raise Hold("container variables beginning JAWS_ belong to the platform")
        self.check_seconds = int(config.get("CHECK_SECONDS", CHECK_SECONDS[0]))
        self.fallback = check_fallback(config.get("CHECK_FALLBACK", ""))
        if not (
            ECR.fullmatch(self.repository) and LABEL.fullmatch(self.bot)
            and config["RECORDS_BUCKET"] and config["RECORDS_CONTAINER_PATH"].startswith("/")
            and re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", config["INSTANCE_ID"])
            and self.stop_signal == "SIGINT" and self.ready_marker
            and self.poll_seconds > 0 and self.drain_seconds > 0 and self.health_seconds > 0
            and CHECK_SECONDS[0] <= self.check_seconds <= CHECK_SECONDS[1]
        ):
            raise Hold("invalid dedicated host configuration")
        os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = config["AWS_REGION"]

    def validate_image(self, image):
        repo, sep, digest = image.partition("@")
        if not sep or repo != self.repository or not DIGEST.fullmatch(digest):
            raise Hold("image must pin a digest in the enrolled ECR repository")

    def observe(self, attempt):
        """Report the host, and what became of one attempt."""
        try:
            state, current, seconds = self.look()
        except Hold as exc:
            # The journal can still say what became of the attempt.
            print(f"braveheart-governed: {exc}", file=sys.stderr)
            state, current, seconds = "uncertain", None, None
        return observation(state, current) | {"running_seconds": seconds, "outcome": self.journal.outcome(attempt)}

    def look(self):
        current = self.journal.current()
        if not current or self.journal.pending():
            return "uncertain", None, None
        container = actual()
        if self.enrolled(container, current, "running"):
            try:
                return "ready", current, running_seconds(container["pid"])
            except Hold:
                return "uncertain", None, None  # It exited after Docker answered. The next look sees that.
        gone = container is None and current.get("stopped")
        if gone or self.enrolled(container, current, "exited"):
            return "stopped", current, None
        return "uncertain", None, None

    def enrolled(self, container, wanted, status):
        expected = wanted | {"status": status}
        if self.offline:
            expected["network_mode"] = "none"
        return matches(container, expected)

    def running(self, wanted):
        return self.enrolled(actual(), wanted, "running")

    def offline_smoke(self, attempt, image):
        self.validate_image(image)
        if not self.offline:
            raise Hold("offline smoke requires Lichess to be disabled")
        current = self.journal.current()
        if (self.journal.pending() or not current or current["attempt"] != attempt
                or current["image"] != image or not self.running(current)):
            raise Hold("the enrolled offline revision is not running")
        self.resolved_environment()
        check, argv = self.check_command(image, current["image_id"])
        output, lost = None, False
        if argv:
            reason, code, elapsed, output, lost = run_check(current["id"], argv, self.check_seconds)
            if not self.running(current):
                raise Hold("the offline revision changed while verification was running")
            check.update(outcome="failed" if reason else "passed", reason=reason, exit_code=code,
                         duration_ms=elapsed, details_sha256=checksum(output))
        passed = check["outcome"] == "passed"
        # "pass" is the word the Worker waits for. The check's own outcome is in the check member.
        facts = {"state": "ready", "outcome": "pass" if passed else "fail", "attempt": attempt, "image": image,
                 "revision": current["revision"], "network_mode": "none"}
        return smoke_report(facts, check, output, lost), passed

    def check_command(self, image, image_id):
        """Find an image's check: its label, or else the host's entry for that digest."""
        labels = json.loads(docker("image", "inspect", "--format", "{{json .Config.Labels}}", image_id)) or {}
        check = {"schema": "jaws.check-result/1", "context": "stage", "label": CHECK_LABEL,
                 "command_source": None, "argv_sha256": None, "outcome": "failed", "reason": "missing_label",
                 "exit_code": None, "duration_ms": None, "details_sha256": None}
        value = labels.get(CHECK_LABEL)
        if value is not None:
            check["command_source"] = "label"
        else:
            value = self.fallback.get(image.partition("@")[2])
            if value is None:
                return check, None
            check.update(command_source="host_fallback", label=None)
        check["argv_sha256"] = checksum(str(value).encode(errors="surrogatepass"))
        try:
            argv = parse_label(value)
        except (ValueError, TypeError, AttributeError):
            check["reason"] = "malformed_label"
            return check, None
        check["reason"] = None
        return check, argv

    def image_id(self, image):
        image_id = json.loads(docker("image", "inspect", "--format", "{{json .Id}}", image))
        if not DIGEST.fullmatch(image_id):
            raise Hold("Docker returned an invalid image ID")
        return image_id

    def pull(self, image, previous):
        registry = self.repository.split("/", 1)[0]
        token = command("aws", "ecr", "get-login-password", timeout=20).stdout
        docker("login", "--username", "AWS", "--password-stdin", registry, data=token, timeout=20)
        docker("pull", "--quiet", image, timeout=300)
        if previous:
            docker("pull", "--quiet", previous["image"], timeout=300)
            if self.image_id(previous["image"]) != previous["image_id"]:
                raise Hold("retained predecessor does not match its running image ID")
        return self.image_id(image)

    def retained(self, image):
        """Find the image a restore goes back to. Only fetch it if the host no longer has it."""
        try:
            return self.image_id(image)
        except CommandRejected:
            return self.pull(image, None)

    def resolved_environment(self):
        env = self.container_env.copy()
        for entry in self.config["SECRET_PARAMETERS"].split():
            name, parameter = shlex_pair(entry)
            if name == "LICHESS_ENABLED":
                raise Hold("a runtime secret cannot override LICHESS_ENABLED")
            # JSON preserves the exact value, including any trailing whitespace.
            value = json.loads(command(
                "aws", "ssm", "get-parameter", "--name", parameter,
                "--with-decryption", "--query", "Parameter.Value", "--output", "json", timeout=20,
            ).stdout)
            if not isinstance(value, str) or not value or any(c in value for c in "\r\n\x00"):
                raise Hold("invalid runtime secret value")
            env[name] = value
        if not self.config["SECRET_PARAMETERS"].split():
            raise Hold("missing runtime secret reference")
        return env

    @contextlib.contextmanager
    def environment(self):
        env = self.resolved_environment()
        with tempfile.TemporaryFile(mode="w+", dir="/run") as file:
            for name, value in env.items():
                file.write(f"{name}={value}\n")
            file.flush()
            # The Docker client reads this file. It disappears even if we are killed.
            yield f"/proc/{os.getpid()}/fd/{file.fileno()}"

    def ship(self, final):
        flush_records(self.config, self.records, final)

    def drain(self, attempt, phase, wanted):
        container = actual()
        if container:
            if not matches(container, wanted):
                raise Hold("unexpected container during drain")
            if container["status"] == "running" and self.journal.phase(attempt) == phase:
                # The intent is durable before SIGINT. A lost acknowledgement must
                # never turn into a second SIGINT (the bot can abort the game).
                self.journal.move(attempt, phase + "-signaled")
                docker("kill", f"--signal={self.stop_signal}", container["id"])
            deadline = time.monotonic() + self.drain_seconds
            while container and container["status"] == "running":
                if time.monotonic() >= deadline:
                    raise Hold("drain still awaiting graceful exit")
                time.sleep(self.poll_seconds)
                container = actual()
                if container and not matches(container, wanted):
                    raise Hold("container changed during drain")
            if container and container["status"] not in ("created", "exited"):
                raise Hold("cannot establish that the predecessor exited")
        self.ship(final=True)
        if container:
            docker("rm", container["id"])
        if actual() is not None:
            raise Hold("container name is still occupied after drain")

    def launch(self, wanted, env_path):
        image = wanted["image"]
        container = actual()
        if container is None:
            if self.image_id(image) != wanted["image_id"]:
                raise Hold("pinned image is unavailable or changed")
            digest_dir = RECORDS / image.split("@", 1)[1].replace(":", "-", 1)
            digest_dir.mkdir(parents=True, exist_ok=True)
            os.chown(digest_dir, 1000, 1000)
            try:
                network = ("--network", "none") if self.offline else ()
                docker(
                    "create", "--name", NAME, "--pull=never", "--restart=no",
                    *network,
                    "--label", "braveheart.revision=" + wanted["revision"],
                    "--label", "braveheart.attempt=" + wanted["attempt"],
                    "--log-driver", "awslogs",
                    "--log-opt", "awslogs-region=" + self.config["AWS_REGION"],
                    "--log-opt", "awslogs-group=" + self.config["LOG_GROUP"],
                    "--log-opt", "awslogs-stream=app-" + wanted["revision"],
                    "--env-file", env_path, "--volume", f"{digest_dir}:{self.config['RECORDS_CONTAINER_PATH']}",
                    image,
                )
            except CommandRejected:
                if actual() is None:
                    return None
                # Docker may have created the named container before returning
                # an error. Reconcile it using the same launch intent.
            container = actual()
        if not matches(container, wanted):
            raise Hold("created container does not match the pinned image and revision")
        if container["status"] == "created":
            try:
                docker("start", container["id"], timeout=30)
            except CommandRejected:
                after = actual()
                if matches(after, wanted | {"id": container["id"]}) and after["status"] in ("created", "exited"):
                    return None
                if not matches(after, wanted | {"id": container["id"], "status": "running"}):
                    raise
        time.sleep(self.health_seconds)
        ready = actual()
        if not matches(ready, wanted | {"id": container["id"], "status": "running"}):
            return None
        log = command("docker", "logs", "--tail", "200", ready["id"])
        lines = (log.stdout + log.stderr).decode(errors="replace").lower()
        if self.ready_marker.lower() not in lines:
            return None
        if not self.offline and f"welcome {self.bot.lower()}!" not in lines:
            return None
        if self.running(wanted | {"id": ready["id"]}):
            return wanted | {"id": ready["id"]}
        return None

    def apply(self, attempt, expected, image, mode="deploy"):
        """Replace what the host runs, or what it last ran.

        If a deploy's image is not ready, the host goes back to the image it was running.
        If a restore's image is not ready, the host stops, because the image it replaced was rejected.
        """
        self.validate_image(image)
        journal = self.journal
        previous = journal.current()
        receipt = journal.attempt(attempt)
        if receipt:
            if (expected or "", image, mode) != (receipt["expected"], receipt["image"], journal.plan(attempt)[0]):
                raise Hold("attempt already binds different inputs")
            if receipt["outcome"] is not None:
                return json.loads(receipt["outcome"])
        else:
            if journal.pending():
                raise Hold("a different attempt needs reconciliation")
            state = None
            if expected is None:
                if previous is not None or actual() is not None:
                    raise Hold("initialization requires an empty dedicated host")
            else:
                state = self.look()[0]
                if state not in ("ready", "stopped"):
                    raise Hold("the running predecessor cannot be verified")
                if expected != previous["revision"]:
                    return journal.reject(attempt, expected, image, mode, previous)
            journal.claim(attempt, expected or "", image, mode, stopped=state == "stopped")
        stopped = journal.plan(attempt)[1]

        with contextlib.ExitStack() as stack:
            try:
                env_path = stack.enter_context(self.environment())
            except (Hold, OSError, ValueError) as exc:
                if journal.phase(attempt) != "prepare":
                    raise
                print(f"braveheart-governed: runtime environment preparation failed ({type(exc).__name__})",
                      file=sys.stderr)
                return journal.finish(attempt, "failed", previous)
            phase = journal.phase(attempt)
            if phase == "prepare":
                try:
                    if mode == "restore":
                        image_id = self.retained(image)
                    else:
                        # A host that was stopped is not rolled back, so it needs no predecessor image.
                        image_id = self.pull(image, None if stopped else previous)
                    if self.offline and mode == "deploy":
                        # An image that cannot be checked must not replace one that can.
                        check, argv = self.check_command(image, image_id)
                        if not argv:
                            raise Hold(f"the image names no usable check ({check['reason']})")
                except Hold as exc:
                    print(f"braveheart-governed: {exc}", file=sys.stderr)
                    return journal.finish(attempt, "failed", previous)
                candidate = {"revision": revision(), "attempt": attempt, "image": image, "image_id": image_id}
                phase = "drain-old" if previous else "candidate"
                journal.move(attempt, phase, candidate)
            candidate = json.loads(journal.attempt(attempt)["candidate"])
            if phase.startswith("drain-old"):
                self.drain(attempt, "drain-old", previous)
                phase = "candidate"
                journal.move(attempt, phase)
            if phase == "candidate":
                current = self.launch(candidate, env_path)
                if current:
                    return journal.finish(attempt, "ready", current)
                phase = "drain-candidate"
                journal.move(attempt, phase)
            if phase.startswith("drain-candidate"):
                self.drain(attempt, "drain-candidate", candidate)
                if previous is None:
                    return journal.finish(attempt, "failed", None)
                if stopped or mode == "restore":
                    good = candidate if mode == "restore" else previous
                    return journal.finish(attempt, "failed", stopped_record(candidate["revision"], attempt, good))
                candidate = {key: previous[key] for key in ("image", "image_id")}
                candidate.update(revision=revision(), attempt=rollback_of(attempt))
                phase = "rollback"
                journal.move(attempt, phase, candidate)
            if phase == "rollback":
                current = self.launch(candidate, env_path)
                if current:
                    return journal.finish(attempt, "rolled-back", current)
                phase = "drain-rollback"
                journal.move(attempt, phase)
            if phase.startswith("drain-rollback"):
                self.drain(attempt, "drain-rollback", candidate)
                return journal.finish(attempt, "failed", stopped_record(candidate["revision"], attempt, previous))
            raise Hold("unrecognized attempt phase")


def shlex_pair(entry):
    name, sep, value = entry.partition("=")
    if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
        raise Hold("invalid environment entry")
    return name, value


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="operation", required=True)
    sub.add_parser("sync-records")
    sub.add_parser("observe").add_argument("attempt")
    seed = sub.add_parser("initialize")
    seed.add_argument("attempt")
    seed.add_argument("image")
    apply = sub.add_parser("apply")
    apply.add_argument("attempt")
    apply.add_argument("expected")
    apply.add_argument("image")
    apply.add_argument("mode", choices=("deploy", "restore"))
    smoke = sub.add_parser("offline-smoke")
    smoke.add_argument("attempt")
    smoke.add_argument("image")
    args = parser.parse_args()
    expected = getattr(args, "expected", None)
    attempt = getattr(args, "attempt", None)
    if (attempt is not None and not LABEL.fullmatch(attempt)) or (expected is not None and not LABEL.fullmatch(expected)):
        parser.error("invalid attempt or expected revision")

    observing = args.operation == "observe"
    os.umask(0o077)
    try:
        ROOT.mkdir(mode=0o700, exist_ok=True)
        with (ROOT / "adapter.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if observing:
                    print(json.dumps(observation("busy") | UNREAD))
                    return 0
                raise Hold("another host operation owns the lock") from None
            records = runpy.run_path(str(Path(__file__).with_name("container-records-sync.py")))
            config = records["load_config"](CONFIG)
            with contextlib.closing(sqlite3.connect(ROOT / "journal.sqlite3")) as db:
                db.row_factory = sqlite3.Row
                host = Host(config, records, Journal(db))
                if observing:
                    result = host.observe(attempt)
                elif args.operation == "sync-records":
                    host.ship(final=False)
                    return 0
                elif args.operation == "offline-smoke":
                    report, passed = host.offline_smoke(attempt, args.image)
                    sys.stdout.buffer.write(report.encode() + b"\n")
                    return 0 if passed else 1
                else:
                    result = host.apply(attempt, expected, args.image, getattr(args, "mode", "deploy"))
        print(json.dumps(result))
        return 0 if observing or result["state"] == "ready" else 1
    except (Hold, OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        detail = str(exc) if isinstance(exc, Hold) else type(exc).__name__
        print(f"braveheart-governed: {detail}", file=sys.stderr)
        if observing:
            print(json.dumps(observation("uncertain") | UNREAD))
            return 0
        return 1


if __name__ == "__main__":
    sys.exit(main())

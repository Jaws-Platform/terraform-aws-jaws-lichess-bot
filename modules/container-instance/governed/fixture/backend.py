#!/usr/bin/python3
"""Docker and AWS substitutes for the isolated Linux rehearsal.

The bot stand-in is a real Linux process. It holds an exclusive identity lock,
catches the same SIGINT as Braveheart and writes a final PGN before exiting.
An image check is a real process too, started through a stand-in for the
Docker Engine API, so the adapter ends it the way it would on a host.
"""

import fcntl
import hashlib
import http.server
import json
import os
import shutil
import signal
import socketserver
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path("/fixture-state")
CONTAINER = ROOT / "container.json"
REPO = "111111111111.dkr.ecr.us-east-1.amazonaws.com/lichess-bot"
CHECK_LABEL = "io.github.jaws-platform.check.v1"
LABEL_VALUE = '["python","/opt/beacon_bot.py","smoke"]'
FALLBACK_VALUE = '["python","/opt/legacy_bot.py","smoke"]'
# Fixture digests repeat one digit. Digests a and f carry no label, and e names its check in shell form.
LABELS = {"b": LABEL_VALUE, "c": LABEL_VALUE, "d": LABEL_VALUE, "e": "python /opt/beacon_bot.py smoke"}


def emit(event, **fields):
    with (ROOT / "events.jsonl").open("a") as events:
        events.write(json.dumps({"event": event} | fields) + "\n")


def save(container):
    CONTAINER.write_text(json.dumps(container))


def image_id(image):
    return "sha256:" + hashlib.sha256(image.encode()).hexdigest()


def live(container):
    if "pid" not in container:
        return False
    try:
        state = Path(f"/proc/{container['pid']}/stat").read_text().split(") ", 1)[1][0]
        return state != "Z"
    except FileNotFoundError:
        return False


def bot(container):
    info = ROOT / f"{container['id']}.log"
    if container["network_mode"] == "none":
        signal.signal(signal.SIGINT, lambda _signal, _frame: sys.exit(0))
        info.write_text("Braveheart offline service ready\n")
        signal.pause()
        return 0
    with (ROOT / "identity.lock").open("a") as identity:
        try:
            fcntl.flock(identity, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit("identity-overlap", image=container["image"])
            return 2

        def finish(signum, _frame):
            emit("signal", signal=signum, image=container["image"], attempt=container["attempt"])
            while (ROOT / "hold-drain").exists():
                time.sleep(.04)
            pgn = (f'[Event "Braveheart development rehearsal"]\n'
                   f'[Site "https://lichess.org/{container["game"]}"]\n'
                   '[UTCDate "2026.12.04"]\n[White "FixtureBot"]\n[Black "FixtureOpponent"]\n'
                   '[Result "1-0"]\n\n1. e4 e5 2. Qh5 1-0\n')
            record = Path(container["volume"]) / f"game - {container['game']}.pgn"
            with record.open("w") as handle:
                handle.write(pgn)
                handle.flush()
                os.fsync(handle.fileno())
            emit("finished-game", image=container["image"], game=container["game"],
                 checksum=hashlib.sha256(pgn.encode()).hexdigest())
            emit("identity-released", image=container["image"])
            sys.exit(0)

        signal.signal(signal.SIGINT, finish)
        emit("identity-acquired", image=container["image"], attempt=container["attempt"])
        info.write_text("Welcome FixtureBot!\nYou're connected and awaiting challenges.\n"
                        if not container["image"].endswith("c" * 64) else "Candidate health check failed.\n")
        signal.pause()
    return 0


def docker(*args):
    op, *params = args
    container = json.loads(CONTAINER.read_text()) if CONTAINER.exists() else None
    if op == "login":
        assert sys.stdin.read() == "fixture-registry\n"
    elif op == "pull":
        assert params[-1].startswith(REPO + "@sha256:")
        emit("pulled", image=params[-1])
    elif op == "image" and params[2] == "{{json .Config.Labels}}":
        digit = next(d for d in "abcdef" if image_id(f"{REPO}@sha256:{d * 64}") == params[-1])
        print(json.dumps({CHECK_LABEL: LABELS[digit]} if digit in LABELS else None))
    elif op == "image":
        assert params[:3] == ["inspect", "--format", "{{json .Id}}"]
        print(json.dumps(image_id(params[-1])))
    elif op == "ps":
        assert params[-1] == "name=^/app$"
        if container:
            print(container["id"])
    elif op == "container":
        assert container and params[-1] == container["id"]
        result = ("running" if live(container) else "exited") if "pid" in container else "created"
        print(json.dumps([container["id"], container["image"], image_id(container["image"]),
                          result, container["restart"], container["revision"], container["attempt"],
                          container["network_mode"], container["pid"] if live(container) else 0]))
    elif op == "create":
        assert container is None and "--pull=never" in params and "--restart=no" in params
        network = params[params.index("--network") + 1] if "--network" in params else "default"
        env = {line for line in Path(params[params.index("--env-file") + 1]).read_text().splitlines()}
        assert env == ({"LICHESS_ENABLED=false", "LICHESS_TOKEN=fixture-token"} if network == "none"
                       else {"LICHESS_TOKEN=fixture-token"})
        sequence = ROOT / "sequence"
        number = 1 + (int(sequence.read_text()) if sequence.exists() else 0)
        sequence.write_text(str(number))
        container = dict(
            id=f"container-{number}", game=f"Dv{number:06}", image=params[-1], restart="no",
            network_mode=network,
            volume=params[params.index("--volume") + 1].split(":", 1)[0],
            attempt=next(item.split("=", 1)[1] for item in params if item.startswith("braveheart.attempt=")),
            revision=next(item.split("=", 1)[1] for item in params if item.startswith("braveheart.revision=")),
        )
        save(container)
        emit("created", image=container["image"], attempt=container["attempt"])
        print(container["id"])
    elif op == "start":
        assert container and params == [container["id"]] and "pid" not in container
        if container["image"].endswith("d" * 64):
            return 1
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "bot", json.dumps(container)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        container["pid"] = proc.pid
        save(container)
        for _ in range(100):
            if (ROOT / f"{container['id']}.log").exists():
                return
            if proc.poll() is not None:
                raise RuntimeError("fixture bot exited before obtaining identity")
            time.sleep(.01)
        raise TimeoutError("fixture bot did not start")
    elif op == "logs":
        assert container and params[-1] == container["id"]
        print((ROOT / f"{container['id']}.log").read_text(), end="")
    elif op == "kill":
        assert container and params == ["--signal=SIGINT", container["id"]]
        os.kill(container["pid"], signal.SIGINT)
    elif op == "rm":
        assert container and params == [container["id"]] and not live(container)
        CONTAINER.unlink()
    else:
        raise ValueError(op)


class Api(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parts = self.path.strip("/").split("/")
        if parts[0] == "exec" and parts[2:] == ["json"]:
            proc = self.server.checks[parts[1]].get("proc")
            code = proc and proc.poll()
            self.reply(200, {"Running": proc is not None and code is None, "Pid": proc.pid if proc else 0,
                             "ExitCode": None if code is None else code if code >= 0 else 128 - code})
        elif parts[0] == "containers" and parts[2:] == ["top"]:
            pids = self.server.pids(parts[1]) + [check["proc"].pid for check in self.server.checks.values()
                                                  if check["container"] == parts[1] and "proc" in check]
            self.reply(200, {"Titles": ["UID", "PID", "CMD"], "Processes": [["1000", str(pid), "x"] for pid in pids]})
        else:
            self.reply(404, {"message": "not part of the stand-in"})

    def do_POST(self):
        parts = self.path.strip("/").split("/")
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if parts[0] == "containers" and parts[2:] == ["exec"]:
            name = uuid.uuid4().hex
            self.server.checks[name] = {"container": parts[1], "argv": self.server.command(parts[1], body),
                                        "env": dict(entry.split("=", 1) for entry in body.get("Env", []))}
            self.reply(201, {"Id": name})
        elif parts[0] == "exec" and parts[2:] == ["start"]:
            check = self.server.checks[parts[1]]
            assert body == {"Detach": False, "Tty": False} and "proc" not in check
            # Without the upgrade, Docker 28 sends the output chunked and keeps the connection open.
            assert (self.headers["Connection"], self.headers["Upgrade"]) == ("Upgrade", "tcp")
            # Docker starts an exec as the leader of its own session.
            proc = check["proc"] = subprocess.Popen(
                check["argv"], env=os.environ | check["env"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
            self.send_response(101, "UPGRADED")
            self.send_header("Connection", "Upgrade")
            self.send_header("Upgrade", "tcp")
            self.send_header("Content-Type", "application/vnd.docker.multiplexed-stream")
            self.end_headers()
            self.close_connection = attached = True
            while data := os.read(proc.stdout.fileno(), 65536):
                if attached:
                    try:
                        self.wfile.write(b"\x01\x00\x00\x00" + len(data).to_bytes(4, "big") + data)
                        self.wfile.flush()
                    except OSError:
                        attached = False  # Like Docker, keep the process when the client leaves.
            proc.wait()
        else:
            self.reply(404, {"message": "not part of the stand-in"})


class Daemon(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The part of the Docker Engine API that the adapter uses to run a check.

    command(container, body) returns the process to start for an exec request.
    pids(container) lists the container's other processes.
    """

    daemon_threads = True

    def __init__(self, path, command, pids):
        self.command, self.pids, self.checks = command, pids, {}
        super().__init__(str(path), Api)


def fixture_exec(name, body):
    container = json.loads(CONTAINER.read_text())
    assert name == container["id"] and live(container) and container["network_mode"] == "none"
    digit = container["image"][-1]
    assert body == {"AttachStdin": False, "AttachStdout": True, "AttachStderr": False, "Tty": False,
                    "Env": ["JAWS_CHECK=stage"], "Cmd": json.loads(LABELS.get(digit, FALLBACK_VALUE))}
    return [sys.executable, str(Path(__file__).resolve()), "check"]


def check():
    """The image's check. A file in the fixture state selects how it behaves."""
    mode = (ROOT / "check-mode").read_text().strip() if (ROOT / "check-mode").exists() else "pass"
    if os.environ.get("JAWS_CHECK") != "stage":
        return 9
    evidence = {"uciok": True, "readyok": True, "config_valid": True, "secret_resolved": True,
                "self_game": {"result": "1-0", "moves": 12, "pgn_sha256": "sha256:" + "0" * 64}}
    if mode == "hang":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        (ROOT / "check-pids").write_text(f"{os.getpid()} {child.pid}")
        time.sleep(600)
    if mode == "wide":
        evidence["note"] = "\u00e9" * 2900  # close to the output limit, and longer once escaped
    if mode == "long":
        evidence["note"] = "x" * 7000
    sys.stdout.buffer.write(json.dumps(evidence, ensure_ascii=False).encode() + b"\n")
    if mode == "fail":
        print("fixture engine did not answer", file=sys.stderr)
        return 3
    return 0


def aws(*args):
    if args[:2] == ("ssm", "get-parameter"):
        assert args[3] == "/dev-fixture/lichess-token"
        if (ROOT / "missing-secret").exists():
            return 1
        print('"fixture-token"')
    elif args == ("ecr", "get-login-password"):
        print("fixture-registry")
    elif args[:2] == ("s3", "sync"):
        assert args[3].startswith("s3://dev-fixture-records/")
        destination = ROOT / "archive" / args[3].split("/", 3)[3]
        if destination.name == "meta" and (ROOT / "fail-meta").exists():
            return 1
        for source in Path(args[2]).rglob("*"):
            if source.is_file():
                target = destination / source.relative_to(args[2])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
    else:
        raise ValueError(args)
    return 0


if __name__ == "__main__":
    executable = Path(sys.argv[0]).name
    if executable == "docker":
        sys.exit(docker(*sys.argv[1:]))
    if executable == "aws":
        sys.exit(aws(*sys.argv[1:]))
    if executable == "systemd-run":
        assert sys.argv[1:5] == ["--quiet", "--wait", "--collect", "--property=Type=exec"]
        os.execv(sys.argv[5], sys.argv[5:])
    if sys.argv[1] == "serve":
        container_pids = lambda _name: [json.loads(CONTAINER.read_text())["pid"]]
        Daemon("/var/run/docker.sock", fixture_exec, container_pids).serve_forever()
    if sys.argv[1] == "check":
        sys.exit(check())
    assert sys.argv[1] == "bot"
    sys.exit(bot(json.loads(sys.argv[2])))

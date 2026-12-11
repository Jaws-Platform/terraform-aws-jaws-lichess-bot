#!/usr/bin/python3
"""Docker and AWS substitutes for the isolated Linux rehearsal.

The bot stand-in is a real Linux process. It holds an exclusive identity lock,
catches the same SIGINT as Braveheart and writes a final PGN before exiting.
"""

import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/fixture-state")
CONTAINER = ROOT / "container.json"
REPO = "111111111111.dkr.ecr.us-east-1.amazonaws.com/lichess-bot"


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
                          container["network_mode"]]))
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
    elif op == "exec":
        assert container and live(container) and container["network_mode"] == "none"
        assert params == [container["id"], "python", "/opt/beacon_bot.py", "smoke"]
        print(json.dumps({"uciok": True, "readyok": True, "config_valid": True,
                          "secret_resolved": True, "self_game": {"result": "1-0"}}))
    elif op == "kill":
        assert container and params == ["--signal=SIGINT", container["id"]]
        os.kill(container["pid"], signal.SIGINT)
    elif op == "rm":
        assert container and params == [container["id"]] and not live(container)
        CONTAINER.unlink()
    else:
        raise ValueError(op)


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
    assert sys.argv[1] == "bot"
    sys.exit(bot(json.loads(sys.argv[2])))

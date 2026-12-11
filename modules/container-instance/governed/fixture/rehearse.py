#!/usr/bin/python3
"""Exercise the pinned documents inside the disposable Linux container."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from backend import CONTAINER, REPO, ROOT, live

HOME = Path("/opt/braveheart-governed/v1")
JOURNAL = Path("/var/lib/braveheart-governed/journal.sqlite3")
BASELINE, CANDIDATE, UNHEALTHY, CANNOT_START = (f"{REPO}@sha256:{digit * 64}" for digit in "abcd")


def attempt(name):
    return "a-" + hashlib.sha256(name.encode()).hexdigest()


def doc(operation, **inputs):
    body = json.loads(Path(f"/source/governed/{operation}.json").read_text())
    assert set(inputs) == set(body["parameters"])
    for name, value in inputs.items():
        parameter = body["parameters"][name]
        assert parameter["interpolationType"] == "ENV_VAR"
        assert re.fullmatch(parameter["allowedPattern"], value)
    shell = "\n".join(body["mainSteps"][0]["inputs"]["runCommand"])
    env = os.environ | {f"SSM_{key}": value for key, value in inputs.items()}
    return subprocess.Popen(["/bin/sh", "-c", shell], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def result(proc, code=0):
    stdout, stderr = proc.communicate(timeout=15)
    assert proc.returncode == code, (proc.returncode, stdout, stderr)
    return json.loads(stdout) if stdout else None


def observe(name="watch"):
    observed = result(doc("observe", Attempt=attempt(name)))
    assert set(observed) == {"state", "revision", "attempt", "image"}
    if observed["state"] == "ready":
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", observed["revision"])
        current = json.loads(CONTAINER.read_text())
        assert live(current) and current["restart"] == "no"
        assert all(current[key] == observed[key] for key in ("revision", "attempt", "image"))
    return observed


def apply(name, expected, image):
    return doc("apply", Attempt=attempt(name), ExpectedRevision=expected["revision"], Image=image)


def events():
    path = ROOT / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def wait_for(predicate):
    for _ in range(200):
        if predicate():
            return
        time.sleep(.025)
    raise AssertionError("fixture condition timed out")


def bootstrap():
    assert observe()["state"] == "uncertain"
    def seed():
        return subprocess.Popen([sys.executable, str(HOME / "adapter.py"), "initialize", attempt("seed"), BASELINE],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    seeded = result(seed())
    assert seeded == observe("seed") and seeded["image"] == BASELINE
    snapshot = events()
    assert result(seed()) == seeded and events() == snapshot
    return seeded


def archive_check():
    records = []
    for event in events():
        if event["event"] != "finished-game":
            continue
        digest = event["image"].split("@")[1].replace(":", "-")
        suffix = f"schema=1/engine={digest}/date=2026-12-04/{event['game']}"
        archive = ROOT / "archive" / "records"
        pgn = (archive / "pgn" / (suffix + ".pgn")).read_bytes()
        sidecar = json.loads((archive / "meta" / (suffix + ".json")).read_text())
        checksum = hashlib.sha256(pgn).hexdigest()
        assert checksum == event["checksum"] == sidecar["sha256"]
        assert sidecar["image"] == event["image"] and sidecar["bot"] == "FixtureBot"
        local = Path("/var/lib/braveheart-governed/records") / digest / f"game - {event['game']}.pgn"
        assert local.read_bytes() == pgn
        records.append(dict(game=event["game"], sha256=checksum, image=sidecar["image"]))
    assert records
    return records


def proof(seed, name, **details):
    records = archive_check()
    active = max_active = 0
    for event in events():
        assert event["event"] != "identity-overlap"
        active += {"identity-acquired": 1, "identity-released": -1}.get(event["event"], 0)
        assert 0 <= active <= 1
        max_active = max(max_active, active)
    assert max_active == active == 1
    with sqlite3.connect(JOURNAL) as db:
        receipts = {key: json.loads(value)["state"] for key, value in
                    db.execute("SELECT attempt, outcome FROM attempts")}
    signaled = [e["attempt"] for e in events() if e["event"] == "signal"]
    assert len(signaled) == len(set(signaled))
    timeline = [e for e in events() if e["event"] in ("signal", "identity-acquired", "identity-released")]
    return {"scenario": name, "baseline": seed, "records": records, "maximum_active_identity_holders": max_active,
            "receipts": receipts, "identity_timeline": timeline} | details


def contract():
    seed = bootstrap()
    hold = ROOT / "hold-drain"
    hold.touch()
    change = apply("deploy", seed, CANDIDATE)
    wait_for(lambda: any(event["event"] == "signal" for event in events()))
    busy = observe("deploy")
    assert busy["state"] == "busy"
    assert result(apply("deploy", seed, CANDIDATE), 1) is None
    hold.unlink()
    deployed = result(change)
    assert deployed == observe("deploy") and deployed["image"] == CANDIDATE
    assert deployed["attempt"] == attempt("deploy") and deployed["revision"] != seed["revision"]
    snapshot = events()
    assert result(apply("deploy", seed, CANDIDATE)) == deployed
    assert result(apply("deploy", seed, UNHEALTHY), 1) is None
    assert result(apply("stale", seed, UNHEALTHY), 1)["state"] == "rejected"
    assert result(apply("stale", deployed, UNHEALTHY), 1) is None
    assert events() == snapshot

    running = CONTAINER.read_text()
    CONTAINER.write_text(json.dumps(json.loads(running) | {"image": UNHEALTHY}))
    try:
        assert observe("drifted")["state"] == "uncertain"
        assert result(apply("drifted", deployed, BASELINE), 1) is None
        assert events() == snapshot
    finally:
        CONTAINER.write_text(running)

    helper = HOME / "adapter.py"
    original = helper.read_bytes()
    helper.write_bytes(original + b"\n")
    try:
        assert result(doc("observe", Attempt=attempt("tampered")), 1) is None
        assert result(apply("tampered", deployed, BASELINE), 1) is None
        assert events() == snapshot
    finally:
        helper.write_bytes(original)

    rejected = result(apply("failed-health", deployed, UNHEALTHY), 1)
    recovered = observe("failed-health")
    assert recovered["image"] == deployed["image"] and recovered["revision"] != deployed["revision"]
    assert recovered["attempt"] != attempt("failed-health")
    assert rejected == recovered | {"state": "rolled-back"}
    snapshot = events()
    assert result(apply("failed-health", deployed, UNHEALTHY), 1) == rejected
    assert result(apply("deploy", seed, CANDIDATE)) == deployed and events() == snapshot
    assert recovered == observe("deploy")
    failed_start = result(apply("failed-start", recovered, CANNOT_START), 1)
    after_failed_start = observe("failed-start")
    assert failed_start == after_failed_start | {"state": "rolled-back"}
    assert after_failed_start["image"] == deployed["image"]
    assert after_failed_start["revision"] != recovered["revision"]
    restored = result(apply("manual-rollback", after_failed_start, BASELINE))
    assert restored == observe("manual-rollback") and restored["image"] == seed["image"]
    assert restored["revision"] != seed["revision"]
    return proof(seed, "duplicate, stale, failed health and rollback", busy=busy, deployed=deployed,
                 automatic_rollback=recovered, failed_start_recovery=after_failed_start, explicit_rollback=restored)


def interrupted():
    seed = bootstrap()
    hold = ROOT / "hold-drain"
    hold.touch()
    change = apply("interrupted", seed, CANDIDATE)
    wait_for(lambda: any(event["event"] == "signal" for event in events()))
    assert observe("interrupted")["state"] == "busy"
    change.kill()
    change.communicate(timeout=5)
    uncertain = observe("interrupted")
    assert uncertain["state"] == "uncertain"
    assert result(apply("other", seed, UNHEALTHY), 1) is None
    failed_meta = ROOT / "fail-meta"
    failed_meta.touch()
    hold.unlink()
    assert result(apply("interrupted", seed, CANDIDATE), 1) is None
    assert observe("interrupted")["state"] == "uncertain"
    assert len(list((ROOT / "archive").rglob("*.pgn"))) == 1
    assert not list((ROOT / "archive").rglob("*.json"))
    assert sum(event["event"] == "identity-acquired" for event in events()) == 1
    failed_meta.unlink()
    recovered = result(apply("interrupted", seed, CANDIDATE))
    assert observe("interrupted") == recovered and recovered["image"] == CANDIDATE
    restored = result(apply("rollback", recovered, BASELINE))
    assert restored == observe("rollback") and restored["image"] == seed["image"]
    return proof(seed, "killed helper and partial archive retried", uncertain=uncertain,
                 reconciled=recovered, explicit_rollback=restored)


def offline():
    seed = bootstrap()
    deployed = result(apply("offline-candidate", seed, CANDIDATE))
    assert deployed == observe("offline-candidate")

    def smoke(name="offline-candidate", image=CANDIDATE):
        return doc("offline-smoke", Attempt=attempt(name), Image=image)

    accepted = result(smoke())
    assert accepted["outcome"] == "pass" and accepted["revision"] == deployed["revision"]
    assert accepted["network_mode"] == "none" and result(smoke()) == accepted
    assert result(smoke("stale"), 1) is None
    assert result(smoke(image=BASELINE), 1) is None

    missing = ROOT / "missing-secret"
    missing.touch()
    assert result(smoke(), 1) is None
    missing.unlink()

    running = CONTAINER.read_text()
    CONTAINER.write_text(json.dumps(json.loads(running) | {"network_mode": "default"}))
    assert observe("network-drift")["state"] == "uncertain"
    assert result(smoke(), 1) is None
    CONTAINER.write_text(running)

    restored = result(apply("offline-rollback", deployed, BASELINE))
    assert restored == observe("offline-rollback") and restored["image"] == BASELINE
    rollback_gate = result(smoke("offline-rollback", BASELINE))
    assert rollback_gate["outcome"] == "pass" and rollback_gate["revision"] == restored["revision"]
    assert not any(event["event"] == "identity-acquired" for event in events())
    return {"scenario": "offline", "candidate": accepted, "rollback": rollback_gate,
            "missed_secret_and_network_checks_held": True, "duplicate_gate_reused_revision": True}


if __name__ == "__main__":
    scenario = {"contract": contract, "interrupted": interrupted, "offline": offline}[sys.argv[1]]
    print(json.dumps(scenario(), indent=2))

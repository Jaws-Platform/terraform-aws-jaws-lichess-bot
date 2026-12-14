#!/usr/bin/python3
"""Exercise the pinned documents inside the disposable Linux container."""

import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from backend import CHECK_LABEL, CONTAINER, FALLBACK_VALUE, LABEL_VALUE, REPO, ROOT, emit, live

HOME = Path("/opt/braveheart-governed/v3")
JOURNAL = Path("/var/lib/braveheart-governed/journal.sqlite3")
BASELINE, CANDIDATE, UNHEALTHY, CANNOT_START, MALFORMED, UNLISTED = (
    f"{REPO}@sha256:{digit * 64}" for digit in "abcdef")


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


def output(proc, code=0, timeout=15):
    stdout, stderr = proc.communicate(timeout=timeout)
    assert proc.returncode == code, (proc.returncode, stdout, stderr)
    return stdout


def result(proc, code=0):
    stdout = output(proc, code)
    return json.loads(stdout) if stdout else None


def sha(text):
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def smoke(name, image, code=0, timeout=15):
    """Run the pinned smoke document. Return its report and the bytes the Worker would hash."""
    raw = output(doc("offline-smoke", Attempt=attempt(name), Image=image), code, timeout)
    return (json.loads(raw) if raw else None), raw


def worker_accepts(raw, name, image, revision, chess=True):
    """Apply the checks of Worker v0.8.0, which still reads the chess members of details."""
    report = json.loads(raw)
    assert len(raw.encode()) <= 8192 and raw.endswith("\n") and raw.count("\n") == 1
    assert (report["state"], report["outcome"], report["network_mode"]) == ("ready", "pass", "none")
    assert (report["attempt"], report["image"], report["revision"]) == (attempt(name), image, revision)
    if chess:
        details = report["details"]
        assert all(details[key] is True for key in ("uciok", "readyok", "config_valid", "secret_resolved"))
        assert details["self_game"]["moves"] >= 2 and details["self_game"]["result"] == "1-0"
    return report


def look(name):
    """Run the pinned Observe document and check the members that every report has."""
    observed = result(doc("observe", Attempt=attempt(name)))
    assert list(observed) == ["revision", "attempt", "image", "state", "running_seconds", "outcome"]
    assert (type(observed["running_seconds"]) is int) == (observed["state"] == "ready")
    return observed


def observe(name="watch"):
    """Return the part of a report that an Apply receipt has too."""
    observed = look(name)
    del observed["running_seconds"], observed["outcome"]
    if observed["state"] == "ready":
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", observed["revision"])
        current = json.loads(CONTAINER.read_text())
        assert live(current) and current["restart"] == "no"
        assert all(current[key] == observed[key] for key in ("revision", "attempt", "image"))
    return observed


def apply(name, expected, image, mode="deploy"):
    return doc("apply", Attempt=attempt(name), ExpectedRevision=expected["revision"], Image=image, Mode=mode)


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
    assert busy["state"] == "busy" and look("deploy")["outcome"] is None
    assert result(apply("deploy", seed, CANDIDATE), 1) is None
    hold.unlink()
    deployed = result(change)
    assert deployed == observe("deploy") and deployed["image"] == CANDIDATE
    assert deployed["attempt"] == attempt("deploy") and deployed["revision"] != seed["revision"]
    first = look("deploy")
    assert first["outcome"] == "ready" and look("seed")["outcome"] == "ready" and look("never")["outcome"] == "unknown"
    time.sleep(1.1)
    assert look("deploy")["running_seconds"] > first["running_seconds"]
    snapshot = events()
    assert result(apply("deploy", seed, CANDIDATE)) == deployed
    assert result(apply("deploy", seed, UNHEALTHY), 1) is None
    assert result(apply("stale", seed, UNHEALTHY), 1)["state"] == "rejected"
    assert result(apply("stale", deployed, UNHEALTHY), 1) is None
    assert events() == snapshot
    # A live stage refuses the check, and reads no label when it deploys.
    assert smoke("deploy", CANDIDATE, 1) == (None, "") and events() == snapshot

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

    before = look("deploy")["running_seconds"]
    time.sleep(2)
    rejected = result(apply("failed-health", deployed, UNHEALTHY), 1)
    assert look("failed-health")["outcome"] == "rolled-back"
    assert look("stale")["outcome"] == "rejected" and look("deploy")["running_seconds"] < before + 2
    recovered = observe("failed-health")
    assert recovered["image"] == deployed["image"] and recovered["revision"] != deployed["revision"]
    assert recovered["attempt"] == "rollback-" + attempt("failed-health")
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
    assert look("interrupted")["outcome"] == "open"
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

    accepted, raw = smoke("offline-candidate", CANDIDATE)
    worker_accepts(raw, "offline-candidate", CANDIDATE, deployed["revision"])
    assert accepted["check"]["command_source"] == "label" and accepted["check"]["outcome"] == "passed"
    again, _ = smoke("offline-candidate", CANDIDATE)
    again["check"]["duration_ms"] = accepted["check"]["duration_ms"]
    assert again == accepted
    assert smoke("stale", CANDIDATE, 1) == (None, "")
    assert smoke("offline-candidate", BASELINE, 1) == (None, "")

    missing = ROOT / "missing-secret"
    missing.touch()
    assert smoke("offline-candidate", CANDIDATE, 1) == (None, "")
    missing.unlink()

    running = CONTAINER.read_text()
    CONTAINER.write_text(json.dumps(json.loads(running) | {"network_mode": "default"}))
    assert observe("network-drift")["state"] == "uncertain"
    assert smoke("offline-candidate", CANDIDATE, 1) == (None, "")
    CONTAINER.write_text(running)

    restored = result(apply("offline-rollback", deployed, BASELINE))
    assert restored == observe("offline-rollback") and restored["image"] == BASELINE
    rollback_gate, raw = smoke("offline-rollback", BASELINE)
    worker_accepts(raw, "offline-rollback", BASELINE, restored["revision"])
    assert rollback_gate["check"]["command_source"] == "host_fallback"
    assert not any(event["event"] == "identity-acquired" for event in events())
    return {"scenario": "offline", "candidate": accepted, "rollback": rollback_gate,
            "missed_secret_and_network_checks_held": True, "duplicate_gate_reused_revision": True}


def check():
    seed = bootstrap()
    mode = ROOT / "check-mode"

    # The seed has no label. The host's list supplies its command.
    legacy, raw = smoke("seed", BASELINE)
    worker_accepts(raw, "seed", BASELINE, seed["revision"])
    assert legacy["check"] | {"duration_ms": 0, "details_sha256": ""} == {
        "schema": "jaws.check-result/1", "context": "stage", "label": None, "command_source": "host_fallback",
        "argv_sha256": sha(FALLBACK_VALUE), "outcome": "passed", "reason": None, "exit_code": 0,
        "duration_ms": 0, "details_sha256": ""}

    # Without that entry the running image has no check. The command reports it and fails.
    config = Path("/etc/braveheart-governed/config.env")
    listed = config.read_text()
    config.write_text("".join(line for line in listed.splitlines(True) if not line.startswith("CHECK_FALLBACK=")))
    unlisted, _ = smoke("seed", BASELINE, 1)
    config.write_text(listed)
    assert (unlisted["outcome"], unlisted["details"]) == ("fail", None)
    assert unlisted["check"] == legacy["check"] | {
        "label": CHECK_LABEL, "command_source": None, "argv_sha256": None, "outcome": "failed",
        "reason": "missing_label", "exit_code": None, "duration_ms": None, "details_sha256": None}

    # An image with no usable check fails in Apply, before anything stops the predecessor.
    predecessor = CONTAINER.read_text()
    refused = {}
    for name, image in (("malformed", MALFORMED), ("unlisted", UNLISTED)):
        refused[name] = result(apply(name, seed, image), 1)
        assert refused[name] == seed | {"state": "failed"}
        assert result(apply(name, seed, image), 1) == refused[name]
        assert observe(name) == seed and CONTAINER.read_text() == predecessor
    assert [event["event"] for event in events()].count("created") == 1

    deployed = result(apply("candidate", seed, CANDIDATE))
    passed, raw = smoke("candidate", CANDIDATE)
    worker_accepts(raw, "candidate", CANDIDATE, deployed["revision"])
    assert list(passed) == ["state", "outcome", "attempt", "image", "revision", "network_mode", "details", "check"]
    assert passed["check"]["label"] == CHECK_LABEL and passed["check"]["command_source"] == "label"
    assert passed["check"]["argv_sha256"] == sha(LABEL_VALUE) and passed["check"]["exit_code"] == 0
    assert passed["check"]["details_sha256"] == sha(json.dumps(passed["details"], separators=(", ", ": ")) + "\n")

    # A failed check still reports, and the command fails. Standard error stays on the host.
    mode.write_text("fail")
    failed, raw = smoke("candidate", CANDIDATE, 1)
    assert (failed["state"], failed["outcome"]) == ("ready", "fail") and "did not answer" not in raw
    assert failed["check"] | {"duration_ms": 0} == passed["check"] | {
        "outcome": "failed", "reason": "exit_nonzero", "exit_code": 3, "duration_ms": 0}
    assert failed["details"] == passed["details"]

    # Output never decides. Near the limit it is kept as written, and past the limit only its checksum is.
    mode.write_text("wide")
    wide, raw = smoke("candidate", CANDIDATE)
    worker_accepts(raw, "candidate", CANDIDATE, deployed["revision"])
    wide_bytes = len(raw.encode())
    assert 6144 < wide_bytes <= 7680 and len(wide["details"]["note"]) == 2900
    mode.write_text("long")
    long, raw = smoke("candidate", CANDIDATE)
    worker_accepts(raw, "candidate", CANDIDATE, deployed["revision"], chess=False)
    assert long["details"] is None and long["check"]["outcome"] == "passed" and long["check"]["details_sha256"]

    # A check that outlives its time limit is ended inside the container, with its children.
    mode.write_text("hang")
    began = time.monotonic()
    hung, raw = smoke("candidate", CANDIDATE, 1, timeout=70)
    waited = time.monotonic() - began
    assert 45 <= waited < 55 and (hung["outcome"], hung["details"]) == ("fail", None)
    assert hung["check"] | {"duration_ms": 0} == passed["check"] | {
        "outcome": "failed", "reason": "timeout", "exit_code": None, "duration_ms": 0,
        "details_sha256": sha("")}
    pids = [{"pid": int(pid)} for pid in (ROOT / "check-pids").read_text().split()]
    assert len(pids) == 2 and not any(live(pid) for pid in pids)
    assert observe("candidate") == deployed

    # The same container can be checked again.
    mode.write_text("pass")
    repeated, raw = smoke("candidate", CANDIDATE)
    worker_accepts(raw, "candidate", CANDIDATE, deployed["revision"])
    assert repeated["details"] == passed["details"]
    return {"scenario": "check", "host_fallback": legacy, "missing_label": unlisted, "refused_before_drain": refused,
            "label": passed,
            "failed": failed, "timeout": hung, "seconds_until_timeout_report": round(waited, 1),
            "wide_report_bytes": wide_bytes, "output_past_limit_kept_details": long["details"] is not None}


def crash():
    """Kill the bot in the middle of a game. It gets no chance to finish or to record a result."""
    container = json.loads(CONTAINER.read_text())
    unfinished = Path(container["volume"]) / "game - Crashed1.pgn"
    unfinished.write_text('[Site "https://lichess.org/Crashed1"]\n[UTCDate "2026.12.04"]\n[Result "*"]\n\n1. e4\n')
    os.kill(container["pid"], signal.SIGKILL)
    wait_for(lambda: not live(container))
    emit("identity-released", image=container["image"], crashed=True)


def recover():
    seed = bootstrap()

    def signals():
        return [event["image"] for event in events() if event["event"] == "signal"]

    def created():
        return [event["image"] for event in events() if event["event"] == "created"]

    # A crashed bot is stopped, not uncertain, and a deploy replaces it without signaling it.
    crash()
    crashed = look("seed")
    assert crashed == seed | {"state": "stopped", "running_seconds": None, "outcome": "ready"}
    deployed = result(apply("deploy", seed, CANDIDATE))
    assert deployed == observe("deploy") and deployed["image"] == CANDIDATE and signals() == []

    restored = result(apply("deploy-restore-1", deployed, BASELINE, "restore"))
    assert restored == observe("deploy-restore-1") and restored["image"] == BASELINE and signals() == [CANDIDATE]

    # A restore whose image is not ready stops the host. It never starts the image it replaced.
    second = result(apply("second", restored, CANDIDATE))
    before = created()
    failed = result(apply("second-restore-1", second, UNHEALTHY, "restore"), 1)
    stopped = look("second-restore-1")
    assert created() == before + [UNHEALTHY] and not CONTAINER.exists()
    assert (stopped["state"], stopped["outcome"], stopped["image"]) == ("stopped", "failed", UNHEALTHY)
    assert stopped["attempt"] == attempt("second-restore-1")
    assert failed == {key: stopped[key] for key in ("revision", "attempt", "image")} | {"state": "failed"}
    snapshot = events()
    assert result(apply("second-restore-1", second, UNHEALTHY, "restore"), 1) == failed
    assert result(apply("second-restore-1", second, UNHEALTHY), 1) is None and events() == snapshot

    recovered = result(apply("second-restore-2", stopped, BASELINE, "restore"))
    assert recovered == observe("second-restore-2") and recovered["image"] == BASELINE
    assert not list((ROOT / "archive").rglob("*Crashed1*"))
    return proof(seed, "a crashed bot and a failed restore", crashed=crashed, deployed=deployed, restored=restored,
                 stopped=stopped, recovered=recovered)


if __name__ == "__main__":
    scenario = {"contract": contract, "interrupted": interrupted, "offline": offline, "check": check,
                "recover": recover}[sys.argv[1]]
    print(json.dumps(scenario(), indent=2))

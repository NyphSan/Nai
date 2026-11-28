"""Revalidate the installed CLI and update the existing QQ execution binding."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import NamedTemporaryFile

RUNTIME = Path(__file__).resolve().parents[1]
PROJECT = RUNTIME.parents[1]
PROFILE = PROJECT / "outputs/2026-10-27-gpt-companion-roadmap/runtime-data"
OUTPUT = PROJECT / "outputs/2026-10-31-tulpa-removal"
PREPARE = OUTPUT / "desktop-connection.prepare.json"
BINDING = PROFILE / "character-execution.json"
STATE = PROFILE / "qq-worker-state"
sys.path.insert(0, str(RUNTIME))
import companion_model as model
import companion_model_probe as probe


def read_json(path):
    if path.resolve(strict=True) != path or path.stat().st_size > 262144:
        raise ValueError("unverified_input_path")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def installed_cli():
    base = (Path(os.environ["LOCALAPPDATA"]) / "OpenAI/Codex/bin").resolve(strict=True)
    from_path = shutil.which("codex.exe")
    candidates = [Path(from_path)] if from_path else list(base.glob("*/codex.exe"))
    verified = {
        p for p in candidates if p.is_absolute() and p.is_file() and p.resolve(strict=True) == p
        and p.parent.parent == base and re.fullmatch(r"[0-9a-f]{16}", p.parent.name)
        and p.name.lower() == "codex.exe"
    }
    if len(verified) != 1:
        raise ValueError("installed_cli_identity_unverified")
    return verified.pop()


def stage(report_path):
    cli = installed_cli()
    report = probe.run_probe(str(cli), RUNTIME, timeout=15, profile=probe.REAL_HOME_PROFILE,
                             model=model.REQUIRED_MODEL)
    if (report["probe_result"] != "observed" or report["actual_model_invoked"] is not False
            or report["execution"]["request_count"] != 1):
        raise ValueError("loopback_probe_not_observed")
    atomic_write(report_path, encode(report))
    return {"cli_path": report["cli"]["path"], "cli_sha256": report["cli"]["sha256"]}


def atomic_write(path, data):
    with NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def verify_no_runs():
    ledgers = [*PROFILE.glob("group-routes/*/qq-group-worker-state/terminal-*.sqlite"),
               *PROFILE.glob("private-routes/*/qq-worker-state/accepted-ledger.sqlite")]
    owner_ledger = STATE / "accepted-ledger.sqlite"
    if owner_ledger.exists():
        ledgers.append(owner_ledger)
    for file in ledgers:
        if file.resolve(strict=True) != file:
            raise ValueError("unverified_ledger")
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='visible_agent_runs'").fetchone():
                if db.execute("SELECT 1 FROM visible_agent_runs WHERE status IN ('queued','running') LIMIT 1").fetchone():
                    raise ValueError("execution_active")


def apply_changes(changes, validate):
    before = {path: path.read_bytes() for path in changes}
    applied = []
    try:
        for path, data in changes.items():
            if path.read_bytes() != before[path]:
                raise ValueError("configuration_changed")
            atomic_write(path, data)
            applied.append(path)
        validate()
    except Exception:
        for path in reversed(applied):
            if path.read_bytes() == changes[path]:
                atomic_write(path, before[path])
        raise


def publish(report_path, candidate_path, prepare_hash, binding_hash):
    if (sha256(PREPARE.read_bytes()).hexdigest() != prepare_hash.lower()
            or sha256(BINDING.read_bytes()).hexdigest() != binding_hash.lower()):
        raise ValueError("execution_binding_changed")
    old, binding, candidate, report = map(read_json, (PREPARE, BINDING, candidate_path, report_path))
    old_dir = Path(old["stateDir"])
    new_dir = Path(candidate["stateDir"])
    if (old_dir.parent != STATE or new_dir.parent != STATE or old_dir == new_dir
            or Path(binding["descriptor_path"]) != old_dir / "owner.json"
            or binding["execution_lifecycle"] != "episode"
            or candidate["cliPath"] != report["cli"]["path"]
            or candidate["expectedCliSha256"] != report["cli"]["sha256"]):
        raise ValueError("execution_binding_mismatch")
    result = subprocess.run([binding["node_path"], str(Path(__file__).with_name("service_cli.mjs")),
                             "status", str(candidate_path)], capture_output=True, timeout=6, check=True)
    status = json.loads(result.stdout)
    if status.get("status") != "ready" or status.get("host_alive") is not True:
        raise ValueError("candidate_host_not_ready")
    owner = read_json(new_dir / "owner.json")
    service = read_json(new_dir / "service.json")
    if (owner.get("schema") != "companion-shared-host-v1"
            or service.get("schema") != "companion-shared-service-v1"
            or not owner.get("instance") or owner["instance"] != service.get("instance")
            or owner.get("host_pid") != service.get("host_pid")
            or owner["cli_sha256"].lower() != candidate["expectedCliSha256"].lower()):
        raise ValueError("candidate_cli_mismatch")
    verify_no_runs()
    model_files = [PROFILE / "model-private.json", *PROFILE.glob("private-routes/*/model-private.json"),
                   *PROFILE.glob("group-routes/*/model-group.json")]
    changes = {}
    for path in model_files:
        current = read_json(path)
        if (Path(current["cli_path"]) != Path(old["cliPath"])
                or current["cli_sha256"].lower() != old["expectedCliSha256"].lower()
                or Path(current["capability_evidence"]) != model.PROBE_REPORT):
            raise ValueError("route_cli_binding_conflict")
        changes[path] = encode({**current, "cli_path": candidate["cliPath"],
                                "cli_sha256": candidate["expectedCliSha256"]})
    changes[model.PROBE_REPORT] = encode(report)
    changes[PREPARE] = candidate_path.read_bytes()
    changes[BINDING] = encode({**binding, "descriptor_path": str(new_dir / "owner.json")})
    backup = OUTPUT / (new_dir.name + "-previous")
    backup.mkdir(exist_ok=True)
    for path in changes:
        destination = backup / (path.parent.name + "__" + path.name)
        if not destination.exists():
            atomic_write(destination, path.read_bytes())

    def verify():
        for path in model_files:
            model._validate_capability(read_json(path))

    apply_changes(changes, verify)
    return {"status": "cli_upgrade_published", "routes": len(model_files)}


def main():
    action, *args = sys.argv[1:]
    report = Path(args[0])
    if report.parent != OUTPUT or not re.fullmatch(r"desktop-connection\.recover-[0-9a-f]{24}\.json\.probe\.json", report.name):
        raise ValueError("report_scope_invalid")
    if action == "stage" and len(args) == 1:
        result = stage(report)
    elif action == "publish" and len(args) == 4 and Path(args[1]) == report.with_suffix("").with_suffix(""):
        result = publish(report, Path(args[1]), args[2], args[3])
    else:
        raise ValueError("invalid_arguments")
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        code = str(exc) if type(exc) is ValueError and re.fullmatch("[a-z_]+", str(exc)) else type(exc).__name__
        print(json.dumps({"status": "refused", "reason": code}))
        sys.exit(2)

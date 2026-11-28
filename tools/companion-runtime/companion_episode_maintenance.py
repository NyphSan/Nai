"""One bounded, model-free archive pass for already terminal visible episodes."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from companion_visible_agent import AgentRuntime, PROJECT_ROOT


def maintain(profile_root: Path, runtime_root: Path, surface: str, session_id: str,
             group_id: str | None = None) -> dict[str, str]:
    profile_root = profile_root.resolve(strict=True)
    runtime_root = runtime_root.resolve(strict=True)
    binding = profile_root / "character-execution.json"
    if binding.is_symlink() or not binding.is_file() or binding.stat().st_size > 16384:
        return {"status": "skipped", "code": "binding_unavailable"}
    try:
        value = json.loads(binding.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "skipped", "code": "binding_invalid"}
    if not isinstance(value, dict) or value.get("execution_lifecycle") != "episode":
        return {"status": "skipped", "code": "not_episode_mode"}
    if surface == "owner":
        if runtime_root != profile_root and profile_root not in runtime_root.parents:
            return {"status": "skipped", "code": "scope_invalid"}
        route = "owner"
    elif surface == "group" and isinstance(group_id, str) and group_id.isdigit():
        try:
            routes = json.loads((profile_root / "companion-routes.json").read_text(encoding="utf-8"))
            matches = []
            for row in routes.get("groups", []):
                if not isinstance(row, dict) or row.get("session_id") != session_id or not isinstance(row.get("key"), str):
                    continue
                route_root = Path(row.get("runtime_root", "")).resolve(strict=True)
                if route_root.parent != (profile_root / "group-routes").resolve(strict=True):
                    continue
                if route_root != runtime_root:
                    continue
                worker_file = route_root / "worker-group.json"
                if worker_file.is_symlink() or not worker_file.is_file():
                    continue
                worker = json.loads(worker_file.read_text(encoding="utf-8"))
                if str(worker.get("group_id")) == group_id:
                    matches.append(row["key"])
        except (OSError, json.JSONDecodeError, TypeError, KeyError):
            return {"status": "skipped", "code": "route_unavailable"}
        if len(matches) != 1:
            return {"status": "skipped", "code": "route_unavailable"}
        route = matches[0]
    else:
        return {"status": "skipped", "code": "scope_invalid"}
    try:
        authority_root = profile_root if surface == 'group' else runtime_root
        runtime = AgentRuntime(PROJECT_ROOT, authority_root, surface, route,
                               source_session=session_id)
        if runtime.runtime_root.resolve(strict=True) != runtime_root:
            return {"status": "skipped", "code": "scope_invalid"}
        source = "qq_private" if surface == "owner" else "qq_group"
        now = datetime.now(timezone.utc)
        with closing(runtime._connect()) as db:
            rows = db.execute(
                "SELECT r.run_id, MAX(CASE WHEN e.event_type='archive.pending' THEN e.at END) AS pending_at "
                "FROM visible_agent_runs r LEFT JOIN visible_agent_events e ON e.run_id=r.run_id "
                "WHERE r.source=? AND r.route=? AND r.scope_version='gptniang-visible-v1:episode' "
                "AND r.status NOT IN ('queued','running') "
                "AND r.delivery_status<>'send_unknown' "
                "AND NOT EXISTS (SELECT 1 FROM visible_agent_actions a WHERE a.run_id=r.run_id "
                "AND a.route=r.route AND a.kind='reply' AND a.status IN ('attempting','unknown')) "
                "AND NOT EXISTS (SELECT 1 FROM visible_agent_events done WHERE done.run_id=r.run_id "
                "AND done.event_type='archive.completed') GROUP BY r.run_id "
                # Retry timestamps rotate a repeatedly failing row behind older
                # untouched candidates, while the existing 30-second backoff and
                # 128-row bound keep maintenance finite.
                "ORDER BY CASE WHEN pending_at IS NULL THEN 0 ELSE 1 END, "
                "COALESCE(julianday(pending_at),julianday(r.updated_at)) ASC, "
                "julianday(r.updated_at) ASC LIMIT 128", (source, route)).fetchall()
        selected = None
        for row in rows:
            try:
                pending_at = datetime.fromisoformat(row["pending_at"]) if row["pending_at"] else None
                if pending_at and now - pending_at < timedelta(seconds=30):
                    continue
            except (TypeError, ValueError):
                continue
            selected = row["run_id"]
            break
        if selected is None:
            return {"status": "idle", "code": "no_due_episode"}
        result = runtime.archive_source_episode(selected)
        return {"status": str(result.get("status", "archive_pending")),
                "code": str(result.get("code", "completed"))}
    except Exception:
        return {"status": "archive_pending", "code": "maintenance_unavailable"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile-root", required=True, type=Path)
    parser.add_argument("--runtime-root", required=True, type=Path)
    parser.add_argument("--surface", choices=("owner", "group"), required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--group-id")
    args = parser.parse_args(argv)
    result = maintain(args.profile_root, args.runtime_root, args.surface, args.session_id, args.group_id)
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

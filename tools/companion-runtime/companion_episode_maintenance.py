"""One bounded, model-free pass over terminal episodes and expired sessions."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from companion_visible_agent import AgentRuntime, PROJECT_ROOT
from companion_conversation_session import SESSION_SCOPE, session_window
from companion_conversation_archive import archive_source_session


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
    if not isinstance(value, dict) or value.get("execution_lifecycle") not in {"episode", "session24h"}:
        return {"status": "skipped", "code": "not_episode_mode"}
    lifecycle = value.get("execution_lifecycle")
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
        episode_result = None
        if selected is not None:
            episode_result = runtime.archive_source_episode(selected)
            # One successful legacy archive is a useful bounded maintenance
            # unit. A pending legacy episode must not hold newer session pages
            # behind it; session maintenance gets its own exact-scope pass.
            if episode_result.get("status") == "archived":
                return {"status": "archived", "code": str(episode_result.get("code", "completed"))}
        if lifecycle != "session24h":
            if episode_result is not None:
                return {"status": str(episode_result.get("status", "archive_pending")),
                        "code": str(episode_result.get("code", "completed"))}
            return {"status": "idle", "code": "no_due_episode"}

        # Keep the historical episode scan active after switching lifecycle.
        # Session work is a second bounded pass over only the exact new scope.
        with closing(runtime._connect()) as db:
            candidates = db.execute(
                "SELECT r.thread_id,MIN(r.run_id) AS run_id,MIN(r.created_at) AS created_at,"
                "MAX(CASE WHEN e.event_type='session.archive.pending' THEN e.at END) AS pending_at "
                "FROM visible_agent_runs r LEFT JOIN visible_agent_events e ON e.run_id=r.run_id "
                "WHERE r.source=? AND r.route=? AND r.scope_version=? AND r.native_requested=1 "
                "AND r.thread_id IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM visible_agent_events done JOIN visible_agent_runs d ON d.run_id=done.run_id "
                "WHERE d.thread_id=r.thread_id AND d.source=r.source AND d.route=r.route "
                "AND d.scope_version=r.scope_version AND done.event_type='session.archive.completed') "
                "GROUP BY r.thread_id ORDER BY CASE WHEN pending_at IS NULL THEN 0 ELSE 1 END,"
                "COALESCE(julianday(pending_at),julianday(created_at)),julianday(created_at) LIMIT 128",
                (source, route, SESSION_SCOPE)).fetchall()
            due: list[tuple[datetime, str]] = []
            for candidate in candidates:
                if candidate["pending_at"]:
                    try:
                        pending_at = datetime.fromisoformat(candidate["pending_at"].replace("Z", "+00:00"))
                        if pending_at.tzinfo is None or now - pending_at < timedelta(seconds=30):
                            continue
                    except (TypeError, ValueError, OverflowError):
                        continue
                window = session_window(db, candidate["thread_id"], source, route)
                expires_at = window.get("expires_at") if isinstance(window, dict) else None
                try:
                    expires = datetime.fromisoformat(expires_at[:-1] + "+00:00" if expires_at.endswith("Z") else expires_at)
                    if expires.tzinfo is None or expires > now:
                        continue
                except (AttributeError, TypeError, ValueError, OverflowError):
                    continue
                due.append((expires, candidate["run_id"]))
        if not due:
            if episode_result is not None:
                return {"status": str(episode_result.get("status", "archive_pending")),
                        "code": str(episode_result.get("code", "completed"))}
            return {"status": "idle", "code": "no_due_session"}
        _expires, session_run_id = min(due)
        result = archive_source_session(runtime, session_run_id)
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

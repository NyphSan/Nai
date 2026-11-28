"""Process entry for the Windows-owned Nai Web service and its local login shortcut."""
import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
import json
import os
import sqlite3
import sys

import visible_panel as panel
from web_service_state import ADDRESS, PORT, SERVICE, descriptor_path


def active_panel_runs():
    roots=[panel.PROFILE]
    roots.extend((panel.PROFILE/"private-routes").glob("private-*"))
    roots.extend((panel.PROFILE/"group-routes").glob("group-*"))
    ledgers=[]
    for root in roots:
        if root.is_symlink() or root.resolve()!=root or not root.is_dir():
            raise OSError("route_state_unverified")
        ledgers.append(root/"qq-worker-state"/"accepted-ledger.sqlite")
        ledgers.extend((root/"qq-group-worker-state").glob("terminal-*.sqlite"))
    count=0
    for ledger in ledgers:
        if not ledger.exists():
            continue
        if ledger.is_symlink() or ledger.resolve()!=ledger or not ledger.is_file():
            raise OSError("panel_ledger_unverified")
        with closing(sqlite3.connect(ledger.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='visible_agent_runs'").fetchone():
                count+=db.execute("SELECT count(*) FROM visible_agent_runs WHERE source='plugin' AND status IN ('queued','running','unknown')").fetchone()[0]
    # The CLI is a separate process; only the resident HTTP server knows its live comparisons.
    descriptor=panel._read_descriptor()
    health=panel._panel_http(descriptor,"GET","/api/health") if descriptor else None
    if not isinstance(health,dict):raise OSError("resident_review_activity_unverified")
    review_active=health.get("review_active_runs")
    if review_active is None:
        # One-time upgrade from a server that predates review. A saved comparison makes
        # missing resident activity information unsafe; do not infer idleness from age.
        for root in roots:
            catalog=root/"runtime-data/companion-memory/catalog.sqlite3"
            if not catalog.exists():continue
            if catalog.is_symlink() or catalog.resolve()!=catalog:raise OSError("review_catalog_unverified")
            with closing(sqlite3.connect(catalog.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companion_owner_feedback_review_comparisons'").fetchone():
                    raise OSError("resident_review_activity_unverified")
        review_active=0
    if isinstance(review_active,bool) or not isinstance(review_active,int) or review_active<0:
        raise OSError("resident_review_activity_unverified")
    count+=review_active
    repairs=panel.PROFILE/"qq-worker-state/persona-repairs.sqlite"
    if repairs.exists():
        if repairs.is_symlink() or repairs.resolve()!=repairs or not repairs.is_file():
            raise OSError("repair_ledger_unverified")
        with closing(sqlite3.connect(repairs.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            count+=db.execute("SELECT count(*) FROM repair_tickets WHERE status IN ('queued','diagnosing','applying','verifying')").fetchone()[0]
    return count


def run():
    base=descriptor_path().parent
    base.mkdir(exist_ok=True)
    if base.is_symlink() or base.resolve()!=base:
        raise OSError("unsafe_state_directory")
    log=base/"web-service.log"
    backup=base/"web-service.previous.log"
    if log.is_symlink() or backup.is_symlink():
        raise OSError("unsafe_log")
    if log.exists() and log.stat().st_size>256*1024:
        os.replace(log,backup)
    with log.open("a",encoding="utf-8",buffering=1) as out, redirect_stdout(out), redirect_stderr(out):
        try:
            return panel.serve_fixed()
        except Exception as exc:
            print(f"{SERVICE}: {type(exc).__name__}",flush=True)
            return 2


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("serve","open","code","status","idle","set-password"))
    args=parser.parse_args(argv)
    if args.action=="set-password":
        from web_password import set_password
        set_password(sys.stdin.readline().rstrip("\r\n"))
        print(json.dumps({"status":"password_configured"}))
        return 0
    if args.action=="serve":
        return run()
    if args.action=="idle":
        try: count=active_panel_runs()
        except (OSError,sqlite3.Error):
            print(json.dumps({"status":"unverified"}));return 2
        print(json.dumps({"status":"idle" if count==0 else "busy","active_panel_runs":count}))
        return 0 if count==0 else 2
    if args.action=="status":
        descriptor=panel._read_descriptor()
        status={"status":"unavailable","address":ADDRESS}
        if descriptor and descriptor.get("service")==SERVICE and descriptor.get("port")==PORT:
            try:
                if panel._panel_http(descriptor,"GET","/api/health"):
                    status.update(status="ready",pid=descriptor["pid"],process_created=descriptor["process_created"])
            except (OSError,ValueError): pass
        print(json.dumps(status))
        return 0 if status["status"]=="ready" else 2
    receipt=panel.open_panel(open_browser=args.action=="open",code_only=args.action=="code")
    if receipt["status"]!="ok":
        if args.action=="open": panel.webbrowser.open(ADDRESS,new=2)
        else: print("奈 Web 服务暂未就绪。",file=sys.stderr)
        return 2
    if args.action=="code": print(receipt["code"])
    return 0


if __name__=="__main__":
    raise SystemExit(main())

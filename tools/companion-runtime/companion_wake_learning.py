"""One bounded internal action; never sends QQ and never resets the daily row."""
from __future__ import annotations
import argparse
import importlib.util
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit


def _bound_chat_scopes(project_root, profile_root, owner_scope, *, include_inactive=False):
    """Resolve only currently registered owner/private/group route bindings."""
    project_root = Path(project_root).resolve(strict=True)
    profile_root = Path(profile_root).resolve(strict=True)
    plugin_root = project_root / "plugins" / "gptniang-core"
    if plugin_root.is_symlink() or not plugin_root.is_dir() or plugin_root.resolve() != plugin_root:
        return []
    if str(plugin_root) not in sys.path:
        sys.path.insert(0, str(plugin_root))
    try:
        import admin_config
        available = admin_config.available_scopes(project_root, profile_root)
        owner = available.get("owner")
        if (not isinstance(owner, dict) or Path(owner.get("root", "")).resolve(strict=True) != profile_root
                or owner.get("session") != owner_scope.get("sessionId")
                or owner.get("peer") != owner_scope.get("conversationId")
                or owner.get("bot") != owner_scope.get("botId")):
            return []
        bridge = admin_config.CompanionBridge(project_root, profile_root, surface="owner")
        result = []
        for route_id, binding in available.items():
            if route_id == "owner" or not isinstance(binding, dict):
                continue
            kind, route_root = binding.get("kind"), binding.get("root")
            if kind not in {"private", "group"} or not isinstance(route_root, Path):
                continue
            try:
                route_root = route_root.resolve(strict=True)
                if route_root.is_symlink() or route_root != Path(binding["root"]).absolute():
                    continue
                if kind == "group":
                    if binding.get("route_active") is not True and not include_inactive:
                        continue
                    resolved = bridge._resolve_route(route_id, require_active=not include_inactive)
                    if (resolved.get("runtime_root") != route_root
                            or resolved.get("session_id") != binding.get("session")
                            or resolved.get("config", {}).get("bot_id") != binding.get("bot")):
                        continue
                    conversation_id = resolved.get("config", {}).get("group_id")
                else:
                    if route_id not in {p.name for p in (profile_root / "private-routes").iterdir()
                                        if p.is_dir() and not p.is_symlink()}:
                        continue
                    peer = binding.get("peer")
                    if (not isinstance(peer, str) or route_id != "private-" +
                            __import__("hashlib").sha256(peer.encode("utf-8")).hexdigest()[:12]):
                        continue
                    config_file = route_root / "config.json"
                    if config_file.is_symlink() or not config_file.is_file():
                        continue
                    config = json.loads(config_file.read_text(encoding="utf-8-sig"))
                    if not isinstance(config, dict) or config.get("enabled") is not True:
                        continue
                    conversation_id = peer
                if (not isinstance(conversation_id, str) or not conversation_id
                        or not isinstance(binding.get("session"), str)
                        or not isinstance(binding.get("bot"), str)):
                    continue
                scope = {"personaId": "wakaba_mutsumi", "sessionId": binding["session"],
                         "kind": kind, "conversationId": conversation_id, "botId": binding["bot"]}
                result.append({"id": route_id, "root": route_root, "scope": scope})
            except Exception:
                continue
        return result
    except Exception:
        return []


def _bound_scope_current(project_root, profile_root, owner_scope, route):
    for current in _bound_chat_scopes(project_root, profile_root, owner_scope):
        if (current["id"] == route["id"] and current["scope"] == route["scope"]
                and current["root"] == route["root"]):
            return True
    return False


def _safe_cross_scope_result(value, route_id):
    result = value.get("result") if isinstance(value, dict) else None
    if not isinstance(result, dict):
        return {"status": "failed", "reason": "cross_scope_result_unavailable"}
    value_status, result_status = value.get("status"), result.get("status")
    status = value_status if isinstance(value_status, str) and value_status in {
        "completed", "failed", "no_work", "paused", "superseded"} else "failed"
    safe = {"status": result_status if isinstance(result_status, str) and result_status in {
                "learned", "no_learning", "source_unreadable", "failed", "superseded"} else "failed"}
    reason = result.get("reason")
    if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason):
        safe["reason"] = reason
    source = result.get("source")
    if isinstance(source, str) and len(source) <= 2048:
        try:
            parsed = urlsplit(source)
            if (parsed.scheme == "https" and parsed.hostname in {
                    "science.nasa.gov", "www.iana.org", "iana.org", "plato.stanford.edu"}
                    and not parsed.username and not parsed.password):
                safe["source_host"] = parsed.hostname
        except ValueError:
            pass
    digest = result.get("source_sha256")
    if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
        safe["source_sha256"] = digest
    action_kind = result.get("action_kind", value.get("action_kind"))
    if isinstance(action_kind, str) and action_kind in {"public_read", "link_discovery", "question_clue_review", "question_revisit"}:
        safe["action_kind"] = action_kind
    qid, qrev = result.get("question_id"), result.get("question_revision")
    if isinstance(qid, str) and re.fullmatch(r"[a-f0-9]{32}", qid) and type(qrev) is int and qrev > 0:
        safe["question_id"], safe["question_revision"] = qid, qrev
    if isinstance(result.get("question_progress"), str) and result["question_progress"] in {"open", "partial", "answered", "put_aside"}:
        safe["question_progress"] = result["question_progress"]
    if value.get("recovered_persisted_result") is True:
        safe["recovered_persisted_result"] = True
    if isinstance(result.get("discovery_status"), str) and result["discovery_status"] in {"links_found", "no_public_source"}:
        safe["discovery_status"] = result["discovery_status"]
    offer = result.get("question_offer")
    if isinstance(offer, dict):
        offer_status = offer.get("status")
        offer_id = offer.get("question_id")
        if (offer_status in {"offered", "exists", "closed", "offer_rejected", "result_unverified",
                             "no_question_offer", "release_closed", "offer_write_failed"}
                and isinstance(offer_id, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", offer_id)):
            safe["question_offer"] = {"status": offer_status, "question_id": offer_id}
        elif offer_status in {"offer_rejected", "result_unverified", "no_question_offer", "release_closed",
                              "offer_write_failed"}:
            safe["question_offer"] = {"status": offer_status}
    next_source = result.get("next_source")
    if isinstance(next_source, dict):
        url = next_source.get("url")
        source_id = next_source.get("source")
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            if (parsed and parsed.scheme == "https" and parsed.hostname in {
                    "science.nasa.gov", "www.iana.org", "iana.org", "plato.stanford.edu"}
                    and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
                    and isinstance(source_id, str) and len(source_id) <= 200
                    and re.fullmatch(r"[A-Za-z0-9_.:-]+", source_id)):
                safe["next_source"] = {"source": source_id, "url": url}
        except (TypeError, ValueError):
            pass
    route_id = route_id if isinstance(route_id, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", route_id) else None
    return {"status": status, **({"agenda_id": value["agenda_id"]} if isinstance(value.get("agenda_id"), str)
            and re.fullmatch(r"[a-f0-9]{32}", value["agenda_id"]) else {}),
            **({"source_scope_id": route_id} if route_id else {}),
            **({"action_kind": safe["action_kind"]} if safe.get("action_kind") else {}),
            **({"recovered_persisted_result": True} if safe.get("recovered_persisted_result") else {}),
            "result": safe,
            "send_state": "not_attempted"}


def _owner_learning_enabled(profile_root):
    try:
        profile = Path(profile_root)
        config = json.loads((profile / "config.json").read_text(encoding="utf-8-sig"))
        growth = json.loads((profile / "growth.json").read_text(encoding="utf-8-sig"))
        ownership_path = profile / "persona-runtime" / "ownership.json"
        ownership = (json.loads(ownership_path.read_text(encoding="utf-8-sig"))
                     if ownership_path.is_file() and not ownership_path.is_symlink() else None)
        personal_owner = (isinstance(ownership, dict)
                          and ownership.get("schema") == "nai-personal-runtime-ownership-v1"
                          and ownership.get("owner") == "personal_runtime")
        stop_names = (("persona-runtime/stop-request.json",) if personal_owner else
                      ("worker-private.stop", "worker-private.user-stop",
                       "persona-runtime/stop-request.json"))
        return (isinstance(config, dict) and config.get("daily_learning_enabled") is not False
                and isinstance(growth, dict) and growth.get("enabled") is True
                and not any((profile / name).exists() for name in stop_names))
    except Exception:
        return False


def _owner_binding_current(profile_root, owner_scope):
    try:
        import companion_daily_learning as daily
        daily._verify_primary_binding(Path(profile_root), owner_scope)
        return True
    except Exception:
        return False


def safe_result_summary(value):
    """Return a bounded, safe description of the actual selected-read result."""
    if not isinstance(value, dict):
        return {"status": "failed", "result_verified": False}
    result = value.get("result") if isinstance(value.get("result"), dict) else {}
    summary = {}
    status = value.get("status")
    if isinstance(status, str) and status in {"completed", "failed", "no_work", "paused", "superseded"}:
        summary["status"] = status
    action_kind = value.get("action_kind", result.get("action_kind"))
    if isinstance(action_kind, str) and action_kind in {
            "public_read", "link_discovery", "question_clue_review", "question_revisit"}:
        summary["action_kind"] = action_kind
    agenda_id = value.get("agenda_id")
    if isinstance(agenda_id, str) and re.fullmatch(r"[a-f0-9]{32}", agenda_id):
        summary["agenda_id"] = agenda_id
    qid = result.get("question_id", value.get("question_id"))
    revision = result.get("question_revision", value.get("question_revision"))
    if isinstance(qid, str) and re.fullmatch(r"[a-f0-9]{32}", qid):
        summary["question_id"] = qid
    if type(revision) is int and revision > 0:
        summary["question_revision"] = revision
    source = result.get("source", value.get("source"))
    if isinstance(source, str) and len(source) <= 180:
        try:
            parsed = urlsplit(source)
            if (parsed.scheme.lower() == "https" and parsed.hostname
                    and not parsed.username and not parsed.password and not parsed.fragment):
                summary["source"] = source
        except ValueError:
            pass
    for key, source_key in (("understanding", "understanding"), ("finding", "question_finding"),
                            ("remaining_unknown", "remaining_unknown"), ("reason", "reason")):
        text = result.get(source_key, value.get(source_key))
        if isinstance(text, str) and text.strip():
            summary[key] = text.strip()[:400]
    question_progress = result.get("question_progress", value.get("question_progress"))
    if isinstance(question_progress, str):
        summary["question_progress"] = question_progress
    summary["result_verified"] = bool(
        status == "completed" and result.get("status") in {"learned", "no_learning", "source_unreadable"}
        and isinstance(summary.get("agenda_id"), str))
    source_hash = result.get("source_sha256", value.get("source_sha256"))
    if isinstance(source_hash, str) and re.fullmatch(r"[a-f0-9]{64}", source_hash):
        summary["source_sha256"] = source_hash
    if isinstance(value.get("summary"), str) and value["summary"].strip():
        summary["summary"] = value["summary"].strip()[:400]
    encoded = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > 4000:
        for key in ("remaining_unknown", "finding", "understanding", "reason"):
            if key in summary:
                summary[key] = summary[key][:200]
    return summary


def safe_exploration_summary(value):
    """Project the verified current heartbeat choice for the Deferred handler."""
    if not isinstance(value, dict):
        return {"status": "failed", "result_verified": False}
    output = {}
    status = value.get("status")
    if isinstance(status, str) and status in {"recorded", "stopped", "not_retained", "unavailable"}:
        output["status"] = status
    if isinstance(value.get("experience_id"), str):
        output["experience_id"] = value["experience_id"]
    output["result_verified"] = value.get("result_verified") is True
    for key, limit in (("source", 1000), ("source_sha256", 64), ("source_fact_excerpt", 400),
                       ("feeling", 240), ("follow_up_interest", 400), ("reason", 80)):
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            output[key] = item.strip()[:limit]
    output["exploration"] = {key: output[key] for key in (
        "experience_id", "result_verified", "source", "source_sha256", "source_fact_excerpt",
        "feeling", "follow_up_interest") if key in output}
    return output


def run(root, scope, *, now=None, reader=None, decider=None, profile_root=None,
        require_brain_decision=True, trigger_id=None, questions_only=False, bound_guard=None,
        revisit_only=False, allow_revisit=True, question_id=None, question_revision=None):
    import companion_learning_agenda as agenda
    import companion_daily_learning as daily
    instant = now or datetime.now(timezone.utc)
    origin = datetime.fromisoformat(instant.replace('Z', '+00:00')) if isinstance(instant, str) else instant
    began = time.monotonic()
    clock = lambda: origin + timedelta(seconds=time.monotonic()-began)
    def allowed():
        if bound_guard is not None and not bound_guard():
            return False
        if profile_root is None:
            return True
        try:
            daily._verify_primary_binding(Path(profile_root), scope)
            return _owner_learning_enabled(profile_root)
        except Exception:
            return False
    if not allowed():
        return {"status":"paused", "send_state":"not_attempted"}
    if (question_id is None) != (question_revision is None):
        raise ValueError("question_selector_incomplete")
    selected_question = question_id is not None
    if selected_question:
        if (not isinstance(question_id, str) or not re.fullmatch(r"[a-f0-9]{32}", question_id)
                or type(question_revision) is not int or question_revision < 1):
            raise ValueError("question_selector_invalid")
        import companion_own_questions as own_questions
        current = next((item for item in own_questions.list_questions(root, scope, limit=100).get("items", [])
                        if item.get("question_id") == question_id), None)
        if (not isinstance(current, dict) or current.get("state") not in {"open", "partial"}
                or current.get("revision") != question_revision):
            return {"status": "no_work", "reason": "question_not_current", "question_id": question_id,
                    "question_revision": question_revision, "send_state": "not_attempted"}
    recovered = (agenda.recover_question_offers(root, scope, now=instant)
                 if not revisit_only and not selected_question else {})
    if isinstance(recovered, dict) and recovered.get("status") == "recovered":
        offer = {"status": recovered.get("offer_status")}
        if isinstance(recovered.get("question_id"), str):
            offer["question_id"] = recovered["question_id"]
        return {"status": "completed", "agenda_id": recovered["agenda_id"],
                "action_kind": "public_read",
                "result": {"status": recovered.get("result_status"), "question_offer": offer},
                "recovered_persisted_result": True, "send_state": "not_attempted"}
    # Selected-question mode asks the agenda owner to derive one source candidate
    # from this question only. It never refreshes or inserts other questions.
    if selected_question:
        selected = agenda.build_question_agenda_item(
            root, scope, question_id, question_revision, now=instant)
        selected_item = selected.get("item") if isinstance(selected, dict) else None
        selected_status = selected.get("status") if isinstance(selected, dict) else None
        if selected_status in {"no_source", "stale"} or not isinstance(selected_item, dict):
            reason = {"no_source": "question_no_source", "stale": "question_not_current"}.get(
                selected_status, "question_agenda_unavailable")
            return {"status": "no_work", "reason": reason, "question_id": question_id,
                    "question_revision": question_revision, "send_state": "not_attempted"}
        plan = {"items": [selected_item]}
    else:
        plan = agenda.build_agenda(root, scope, now=instant)
    # New suggestions get one bounded local decision even when all old URLs are
    # terminal. No suggestions means the original stable order is unchanged.
    for item in sorted(plan.get("items", []), key=lambda row: row.get("action_kind") != "question_clue_review"):
        if selected_question and (item.get("question_id") != question_id
                                   or item.get("question_revision") != question_revision):
            continue
        if (item.get("action_kind") == "question_revisit") != revisit_only:
            continue
        if item.get("status") not in {"ready", "retryable", "claimed", "running"}:
            continue
        if item.get("question_id") and not agenda.QUESTION_FOLLOW_RELEASED:
            continue
        if questions_only and not item.get("question_id"):
            continue
        identity = item["agenda_id"]
        claim = agenda.claim_item(root, scope, identity, now=instant, lease_seconds=600,
                                  **({"trigger_id": trigger_id} if trigger_id is not None else {}))
        if claim.get("status") != "claimed":
            continue
        token = claim["claim_token"]
        current = lambda: allowed() and agenda.claim_current(root, scope, identity, token, now=clock())
        if item.get("action_kind") == "trial_reconcile":
            if not current():
                return {"status":"superseded", "reason":"source_or_control_changed", "send_state":"not_attempted"}
            result = agenda.execute_local_item(root, scope, claim["item"], now=clock())
        else:
            actual_reader = reader or daily._production_reader
            def read(url, *, link_terms=None):
                started = agenda.mark_started(root, scope, identity, token, now=clock())
                if started.get("status") != "started":
                    raise ValueError("agenda_source_or_lease_changed")
                return (actual_reader(url, link_terms=link_terms) if link_terms else actual_reader(url))
            try:
                if item.get("action_kind") == "question_clue_review":
                    import companion_question_clues as clues
                    started = agenda.mark_started(root, scope, identity, token, now=clock())
                    result = (clues.review_clue(root, scope, claim["item"],
                        decider=decider or daily._production_decider, lease_guard=current)
                        if started.get("status") == "started" else
                        {"status": "superseded", "reason": "source_or_control_changed"})
                elif item.get("action_kind") == "question_revisit":
                    import companion_question_revisit as revisit
                    started = agenda.mark_started(root, scope, identity, token, now=clock())
                    result = (revisit.execute(root, scope, claim["item"],
                        decider=decider or daily._production_decider, lease_guard=current)
                        if started.get("status") == "started" else
                        {"status": "superseded", "reason": "source_or_control_changed"})
                else:
                    result = daily.run_agenda_item(root, scope, claim["item"], reader=read,
                        decider=decider or daily._production_decider, profile_root=profile_root,
                        require_brain_decision=require_brain_decision, lease_guard=current, now=instant)
            except Exception:
                result = {"status": "failed", "reason": "internal_learning_execution_failed"}
            if result.get("status") not in {"learned", "no_learning", "source_unreadable", "failed", "superseded"}:
                result = {"status": "failed", "reason": "internal_learning_result_invalid"}
            if result.get("status") in {"learned", "no_learning", "source_unreadable", "failed"}:
                try:
                    receipt = agenda.finish_item(root, scope, identity, token, result, now=clock())
                except Exception:
                    receipt = {"status": "finish_failed"}
                if receipt.get("status") in {"lease_lost", "stale"}:
                    result = {"status": "superseded", "reason": receipt["status"]}
                elif receipt.get("status") not in {"learned", "no_learning", "source_unreadable", "retryable", "failed"}:
                    reason = "result_unverified" if receipt.get("status") == "result_unverified" else "finish_failed"
                    # Record execution failure without admitting the rejected business event.
                    fallback = agenda.finish_item(root, scope, identity, token,
                        {"status": "failed", "reason": reason,
                         **({"question_id": item["question_id"],
                             "question_revision": item["question_revision"]}
                            if item.get("question_id") else {})}, now=clock())
                    result = {"status": "failed", "reason": reason, "finalization": fallback.get("status")}
        offer_result = None
        if (result.get("status") in {"learned", "no_learning"}
                and item.get("action_kind") == "public_read" and result.get("question_offer")):
            try:
                offer_result = agenda.offer_question_from_result(root, scope, identity, now=clock())
            except Exception:
                offer_result = {"status": "offer_write_failed"}
            if isinstance(offer_result, dict):
                result["question_offer"] = {key: offer_result[key] for key in ("status", "question_id")
                                             if key in offer_result}
        question_progress = None
        completed_source_action = (result.get("status") in {"learned", "no_learning"}
            and ((item.get("action_kind") == "public_read"
                  and isinstance(result.get("source_sha256"), str)
                  and isinstance(result.get("source"), str) and result.get("source", "").startswith("https://"))
                 or (item.get("action_kind") == "link_discovery"
                     and result.get("discovery_status") in {"links_found", "no_public_source"})))
        if item.get("question_id") and completed_source_action:
            try:
                question_progress = agenda.record_question_progress(root, scope, identity, now=clock())
            except Exception:
                question_progress = {"status": "progress_write_failed"}
        return {"status": "failed" if result.get("status") == "failed" else "completed", "agenda_id": identity,
                "action_kind": item.get("action_kind", "public_read"),
                "result": result, "question_progress": question_progress,
                "agenda": agenda.read_agenda(root, scope, limit=5, now=clock()),
                "send_state": "not_attempted"}
    bound_routes = []
    if (not selected_question and not revisit_only and not questions_only
            and profile_root is not None and scope.get("kind") == "private"):
        project_root = Path(__file__).resolve().parents[2]
        owner_control = Path(profile_root)
        if _owner_learning_enabled(owner_control):
            bound_routes = _bound_chat_scopes(project_root, owner_control, scope)
            for route in bound_routes:
                guard = lambda route=route: (_owner_learning_enabled(owner_control)
                    and _owner_binding_current(owner_control, scope)
                    and _bound_scope_current(project_root, owner_control, scope, route))
                result = run(route["root"], route["scope"], now=instant, reader=reader, decider=decider,
                    profile_root=None, require_brain_decision=require_brain_decision,
                    trigger_id=trigger_id, questions_only=True, bound_guard=guard, allow_revisit=False)
                if result.get("status") != "no_work":
                    return _safe_cross_scope_result(result, route["id"])
    if not selected_question and allow_revisit and not revisit_only:
        result = run(root, scope, now=instant, reader=reader, decider=decider, profile_root=profile_root,
            require_brain_decision=require_brain_decision, trigger_id=trigger_id,
            questions_only=questions_only, bound_guard=bound_guard, revisit_only=True, allow_revisit=False)
        if result.get("status") != "no_work":
            return result
        for route in bound_routes:
            guard = lambda route=route: (_owner_learning_enabled(profile_root)
                and _owner_binding_current(profile_root, scope)
                and _bound_scope_current(Path(__file__).resolve().parents[2], profile_root, scope, route))
            result = run(route["root"], route["scope"], now=instant, reader=reader, decider=decider,
                require_brain_decision=require_brain_decision, trigger_id=trigger_id,
                questions_only=True, bound_guard=guard, revisit_only=True, allow_revisit=False)
            if result.get("status") != "no_work":
                return _safe_cross_scope_result(result, route["id"])
    return {"status": "no_work", "reason": "no_ready_verified_item",
            **({"question_id": question_id, "question_revision": question_revision} if selected_question else {}),
            "agenda": agenda.read_agenda(root, scope, limit=5, now=clock()), "send_state": "not_attempted"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--profile-root")
    parser.add_argument("--now")
    parser.add_argument("--paused", action="store_true")
    parser.add_argument("--trigger-id")
    parser.add_argument("--finalize-trigger", action="store_true")
    parser.add_argument("--failure-reason", default="child_exited_without_result")
    parser.add_argument("--question-id")
    parser.add_argument("--question-revision", type=int)
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args()
    if (args.question_id is None) != (args.question_revision is None):
        parser.error("--question-id and --question-revision must be provided together")
    binding_verified = False
    try:
        import companion_daily_learning as daily
        root = Path(args.root).resolve(strict=True)
        scope = json.loads(args.scope)
        profile = Path(args.profile_root or args.root).resolve(strict=True)
        daily._verify_primary_binding(profile, scope)
        binding_verified = True
        if args.finalize_trigger:
            import companion_learning_agenda as agenda
            result = agenda.interrupt_trigger(root, scope, args.trigger_id, args.failure_reason)
            if scope.get("kind") == "private":
                outcomes = []
                for route in _bound_chat_scopes(Path(__file__).resolve().parents[2], profile, scope,
                                                include_inactive=True):
                    try:
                        outcomes.append(agenda.interrupt_trigger(route["root"], route["scope"],
                            args.trigger_id, args.failure_reason))
                    except Exception:
                        outcomes.append({"status": "unavailable", "affected": False})
                result = {**result, "bound_scope_results": outcomes,
                          "bound_affected_count": sum(int(item.get("affected_count", 0))
                              for item in outcomes if isinstance(item, dict))}
        else:
            result = ({"status": "paused", "send_state": "not_attempted"} if args.paused else
                      run(root, scope, now=args.now, profile_root=profile, trigger_id=args.trigger_id,
                          question_id=args.question_id, question_revision=args.question_revision))
    except Exception:
        result = {"status": "failed", "reason": "wake_learning_unavailable", "send_state": "not_attempted"}
    if binding_verified and args.trigger_id and not args.finalize_trigger:
        try:
            from companion_wake_receipt import record
            record(root, scope, args.trigger_id, result)
        except (OSError, ValueError, KeyError, sqlite3.Error):
            result["internal_receipt_status"] = "unavailable"
    if args.summary_only:
        result = safe_result_summary(result)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()

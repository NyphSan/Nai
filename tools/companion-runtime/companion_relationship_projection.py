"""Conservative, read-only projection of source-backed relationship evidence.

This module deliberately does not infer affinity, personality, or permission.
It accepts only records whose scope, participants, event identity, and source
reference are explicit. Existing experience rows that lack those fields stay
unknown and are not upgraded from summaries or feelings.
"""

from __future__ import annotations

from typing import Any, Iterable


MAX_RECORDS = 256
MAX_TEXT = 500
_RELATIONSHIP_KINDS = {"message", "shared_action"}
_TENDENCY_EVIDENCE_KINDS = {"independent_choice", "counterexample"}


def _nonempty(value: Any, limit: int = 200) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= limit


def _source_ref(record: dict[str, Any]) -> tuple[str, str, str] | None:
    ref = record.get("source_ref")
    if not isinstance(ref, dict) or set(ref) != {"scope_key", "event_id", "source_hash"}:
        return None
    scope_key, event_id, source_hash = (ref.get("scope_key"), ref.get("event_id"), ref.get("source_hash"))
    if not all(_nonempty(value) for value in (scope_key, event_id, source_hash)):
        return None
    if record.get("scope_key") != scope_key or record.get("event_id") != event_id:
        return None
    return scope_key, event_id, source_hash


def project_relationship_context(
    records: Iterable[dict[str, Any]], *, scope_key: str, person_id: str,
) -> dict[str, Any]:
    """Return raw interaction evidence for one exact scope and person.

    The result is evidence only: no affinity score or relationship label is
    generated. A caller must supply an exact, previously authorized scope key;
    this function never resolves aliases or merges QQ/Desktop identities.
    """
    if not _nonempty(scope_key) or not _nonempty(person_id):
        raise ValueError("scope_and_person_required")
    rows = list(records)
    if len(rows) > MAX_RECORDS:
        raise ValueError("too_many_records")

    evidence: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("scope_key") != scope_key:
            continue
        ref = _source_ref(row)
        if ref is None or ref[0] != scope_key or ref in seen:
            continue
        interaction = row.get("interaction")
        if not isinstance(interaction, dict) or set(interaction) != {"kind", "participant_ids"}:
            continue
        participants = interaction.get("participant_ids")
        if (interaction.get("kind") not in _RELATIONSHIP_KINDS or not isinstance(participants, list)
                or len(participants) != 2 or any(not _nonempty(item) for item in participants)
                or len(set(participants)) != 2
                or person_id not in participants or "nai" not in participants):
            continue
        if row.get("actor_id") not in participants or row.get("attribution") != "direct":
            continue
        if row.get("visibility") not in {"private", "scope_only", "public"}:
            continue
        occurred_at = row.get("occurred_at")
        facts = row.get("facts")
        if not _nonempty(occurred_at) or not isinstance(facts, str) or not facts.strip() or len(facts) > MAX_TEXT:
            continue
        seen.add(ref)
        evidence.append({
            "scope_key": scope_key,
            "person_id": person_id,
            "event_id": ref[1],
            "source_hash": ref[2],
            "occurred_at": occurred_at,
            "kind": interaction["kind"],
            "actor_id": row["actor_id"],
            "facts": facts,
            "visibility": row["visibility"],
        })
    evidence.sort(key=lambda item: (item["occurred_at"], item["event_id"]))
    return {
        "status": "evidence" if evidence else "unknown",
        "scope_key": scope_key,
        "person_id": person_id,
        "relationship": "unknown",
        "evidence": evidence,
        "permission_effect": "none",
    }


def project_tendency_evidence(records: Iterable[dict[str, Any]], *, scope_key: str) -> dict[str, Any]:
    """Deduplicate explicitly attributed choices and preserve counterexamples.

    This is not a tendency learner: absent a separate policy and structured
    observed-choice source, it never emits a stable trait. Any valid explicit
    counterexample leaves the proposition contested for review.
    ``source_ref`` must have been resolved against the authoritative event
    store by the caller; this function does not claim an arbitrary dict proves it.
    """
    if not _nonempty(scope_key):
        raise ValueError("scope_required")
    rows = list(records)
    if len(rows) > MAX_RECORDS:
        raise ValueError("too_many_records")
    by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("scope_key") != scope_key or row.get("actor_id") != "nai":
            continue
        ref = _source_ref(row)
        kind = row.get("evidence_kind")
        proposition = row.get("proposition")
        choice = row.get("choice")
        if (ref is None or ref[0] != scope_key or kind not in _TENDENCY_EVIDENCE_KINDS
                or not _nonempty(proposition, 160) or not _nonempty(choice, 160)
                or row.get("attribution") != "direct" or row.get("origin") != "observed_action"):
            continue
        key = (*ref, proposition.strip())
        item = {
            "scope_key": scope_key,
            "event_id": ref[1],
            "source_hash": ref[2],
            "proposition": proposition.strip(),
            "evidence_kind": kind,
            "choice": choice.strip(),
        }
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = item
        elif existing["evidence_kind"] != kind or existing["choice"] != choice.strip():
            # Conflicting interpretations of one source cannot become two
            # independent observations; retain the conflict as a counterexample.
            existing["evidence_kind"] = "counterexample"
            existing["choice_conflict"] = True
    evidence = sorted(by_key.values(), key=lambda item: (item["event_id"], item["source_hash"]))
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in evidence:
        grouped.setdefault(item["proposition"], []).append(item)
    tendencies = []
    for proposition, items in sorted(grouped.items()):
        has_counterexample = any(item["evidence_kind"] == "counterexample" for item in items)
        tendencies.append({
            "proposition": proposition,
            "status": "contested" if has_counterexample else "candidate",
            "stability": "not_established",
            "evidence": items,
        })
    return {"scope_key": scope_key, "tendencies": tendencies, "permission_effect": "none"}


def project_versioned_tendencies(records: Iterable[dict[str, Any]], *, scope_key: str) -> list[dict[str, Any]]:
    """Replay explicit revisions over verified observations in occurrence order."""
    states: dict[str, dict[str, Any]] = {}
    seen = set()
    retired_aliases = set()
    for row in records:
        if not isinstance(row, dict) or row.get("scope_key") != scope_key or row.get("actor_id") != "nai":
            continue
        ref = _source_ref(row)
        proposition = row.get("proposition")
        if ref is None or not _nonempty(proposition, 160):
            continue
        proposition = proposition.strip()
        kind = row.get("evidence_kind")
        if (ref[2], proposition) in seen or proposition in retired_aliases:
            continue
        state = states.get(proposition)
        item = {"event_id": ref[1], "source_hash": ref[2], "proposition": proposition, "evidence_kind": kind}
        if kind in _TENDENCY_EVIDENCE_KINDS:
            checked = project_tendency_evidence([row], scope_key=scope_key)["tendencies"]
            if not checked or kind == "counterexample" and (not state or state["status"] == "retired"):
                continue
            item["choice"] = checked[0]["evidence"][0]["choice"]
            if state is None:
                state = {"proposition": proposition, "status": "candidate", "revision": 0,
                         "evidence": [], "revision_history": []}
                states[proposition] = state
            if state["status"] == "retired" or kind == "counterexample" and row.get("expected_revision") != state["revision"]:
                continue
            state["evidence"].append(item)
            if kind == "counterexample":
                state["status"] = "contested"
        else:
            reason = row.get("review_reason")
            if (not state or state["status"] == "retired" or row.get("expected_revision") != state["revision"]
                    or row.get("origin") != "observed_action" or row.get("attribution") != "direct"
                    or not _nonempty(reason, 240)):
                continue
            item["review_reason"] = reason.strip()
            if kind == "confirm":
                sources = {proof["source_hash"] for proof in state["evidence"]
                           if proof["proposition"] == proposition and proof["evidence_kind"] == "independent_choice"}
                if state["status"] != "candidate" or len(sources) < 2:
                    continue
                state["status"] = "tentatively_stable"
            elif kind == "revise":
                replacement = row.get("replacement")
                if (not _nonempty(replacement, 160) or replacement.strip() in states
                        or replacement.strip() in retired_aliases):
                    continue
                replacement = replacement.strip()
                item["replacement"] = replacement
                del states[proposition]
                retired_aliases.add(proposition)
                states[replacement] = state
                state.update(proposition=replacement, status="candidate")
            elif kind == "retire":
                state["status"] = "retired"
            else:
                continue
        seen.add((ref[2], proposition))
        state["revision"] += 1
        state["updated_at"] = row.get("occurred_at")
        state["revision_history"].append({**item, "revision": state["revision"], "status": state["status"]})
    return list(states.values())

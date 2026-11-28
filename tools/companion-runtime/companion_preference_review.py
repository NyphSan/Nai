"""Read-only, evidence-bounded review of caller-proposed preference candidates.

This module never writes experience or preference data. Candidate descriptions are
labels supplied by the caller; this code checks evidence structure and provenance,
not whether an experience semantically supports a description.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import companion_exploration as exploration
import companion_recent_content as recent


REQUEST_SCHEMA = "nai-preference-review-request-v1"
MAX_CANDIDATES = 12
MAX_EVIDENCE_IDS = 64
MAX_INPUT_BYTES = 64 * 1024
MAX_TEXT = 300
_ID = exploration.RECORD_ID
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_ALLOWED_SOURCE_HOSTS = {
    "github.com", "raw.githubusercontent.com", "api.github.com", "www.bilibili.com",
    "science.nasa.gov", "iana.org", "www.iana.org",
}


def _text(value: Any, *, limit: int = MAX_TEXT) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= limit


def _safe_root(value: str | Path | None) -> Path | None:
    root = recent._project_experiences_root() if value is None else value
    return recent._safe_existing_root(root)


def _verify_exploration_source(ref: str, root: Path) -> str | None:
    """Verify local EXPERIENCE artifacts with the old helper, or safe HTTPS refs."""
    if ref.startswith("experience-artifact:") or Path(ref).is_absolute():
        canonical, error = recent._verify_source(ref, root)
        return canonical if error is None else None
    try:
        parts = urlsplit(ref)
        host = (parts.hostname or "").encode("idna").decode("ascii").lower()
        port = parts.port
    except (UnicodeError, ValueError):
        return None
    if (parts.scheme.lower() != "https" or not host or host not in _ALLOWED_SOURCE_HOSTS
            or parts.username is not None or parts.password is not None
            or port not in (None, 443) or not parts.path.startswith("/")):
        return None
    return urlunsplit(("https", host, parts.path, parts.query, ""))


def _load_choice(root: Path, evidence_id: str) -> dict[str, Any] | None:
    """Use the existing EXPERIENCE validator, then cross-check choice fields."""
    if not isinstance(evidence_id, str) or not _ID.fullmatch(evidence_id):
        return None
    try:
        validated = exploration._load_prior_record(root, evidence_id)
        path = root / evidence_id / "EXPERIENCE.json"
        raw = json.loads(path.read_bytes())
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or raw.get("id") != evidence_id:
        return None
    choice = raw.get("choice_evidence")
    if not isinstance(choice, dict):
        return None

    # The eligibility projection is intentionally ignored. Reconstruct every
    # required condition from the recorded choice and its EXPERIENCE envelope.
    alternatives = choice.get("alternatives")
    urls = [item.get("url") for item in alternatives if isinstance(item, dict)] if isinstance(alternatives, list) else []
    selected = choice.get("selected_url")
    choice_source = choice.get("source")
    reason = choice.get("choice_reason")
    action_id = choice.get("selected_action_id")
    if not (
        raw.get("schema") == exploration.SCHEMA
        and choice.get("subject") == "奈"
        and choice.get("initiator") == "owner"
        and choice.get("scope") == "local_owner_initiated"
        and choice.get("selected_succeeded") is True
        and choice.get("prior_injected") is False
        and choice.get("prior_id") is None
        and choice.get("repeats_prior_selection") is False
        and isinstance(alternatives, list)
        and len(urls) == len(alternatives)
        and all(_text(url, limit=180) for url in urls)
        and len(set(urls)) >= 2
        and selected in urls
        and _text(reason)
        and _text(action_id, limit=40)
        and raw.get("selected_url") == selected
        and raw.get("action_id") == action_id
        and raw.get("choice_reason") == reason
        and raw.get("based_on") is None
        and choice.get("based_on") is None
        and _text(choice_source, limit=2048)
        and isinstance(raw.get("sources"), list)
        and choice_source in raw["sources"]
    ):
        return None

    # Every source reference must resolve through the existing source-path
    # helper beneath the existing EXPERIENCE root. No caller string is opened.
    verified_sources: list[str] = []
    for source_ref in raw["sources"]:
        if not _text(source_ref, limit=2048):
            return None
        canonical = _verify_exploration_source(source_ref, root)
        if canonical is None:
            return None
        verified_sources.append(canonical)
    canonical_choice_source = _verify_exploration_source(choice_source, root)
    if canonical_choice_source is None:
        return None

    digest = raw.get("evidence_sha256")
    if digest is not None and (not isinstance(digest, str) or not _SHA256.fullmatch(digest)):
        return None
    # Include the helper-verified excerpt digest, so records without a separate
    # content digest still cannot count twice when their source summary repeats.
    source_digest = digest or hashlib.sha256(raw["source_excerpt"].encode("utf-8")).hexdigest()
    return {
        "id": evidence_id,
        "source": canonical_choice_source,
        "source_digest": source_digest,
        "selected": selected,
        "alternatives": urls,
    }


def _independent(ids: list[str], valid: dict[str, dict[str, Any]], *,
                 seen_ids: set[str] | None = None, seen_sources: set[str] | None = None,
                 seen_digests: set[str] | None = None) -> tuple[list[str], list[str]]:
    accepted: list[str] = []
    reasons: list[str] = []
    seen_ids = seen_ids if seen_ids is not None else set()
    seen_sources = seen_sources if seen_sources is not None else set()
    seen_digests = seen_digests if seen_digests is not None else set()
    for evidence_id in ids:
        if evidence_id in seen_ids:
            reasons.append(f"duplicate_event:{evidence_id}")
            continue
        seen_ids.add(evidence_id)
        evidence = valid.get(evidence_id)
        if evidence is None:
            reasons.append(f"unverified_event:{evidence_id}")
            continue
        if evidence["source"] in seen_sources:
            reasons.append(f"duplicate_source:{evidence_id}")
            continue
        if evidence["source_digest"] in seen_digests:
            reasons.append(f"duplicate_digest:{evidence_id}")
            continue
        seen_sources.add(evidence["source"])
        seen_digests.add(evidence["source_digest"])
        accepted.append(evidence_id)
    return accepted, reasons


def review_preferences(request: Any, *, experiences_root: str | Path | None = None) -> dict[str, Any]:
    """Return structural evidence states; never infer semantic fit or stable traits.

    experiences_root is an isolated-test seam. Production callers should omit
    it and use the fixed existing EXPERIENCE root.
    """
    if not isinstance(request, dict) or request.get("schema") != REQUEST_SCHEMA:
        return {"status": "invalid_request", "reason": "schema_invalid", "candidates": []}
    candidates = request.get("candidates")
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= MAX_CANDIDATES:
        return {"status": "invalid_request", "reason": "candidate_limit_invalid", "candidates": []}
    root = _safe_root(experiences_root)
    if root is None:
        return {"status": "unavailable", "reason": "experience_root_unavailable", "candidates": []}

    parsed: list[dict[str, Any]] = []
    all_ids: list[str] = []
    candidate_ids: set[str] = set()
    for item in candidates:
        if not isinstance(item, dict):
            return {"status": "invalid_request", "reason": "candidate_invalid", "candidates": []}
        candidate_id = item.get("id")
        if not _text(candidate_id, limit=80) or candidate_id in candidate_ids:
            return {"status": "invalid_request", "reason": "candidate_id_invalid", "candidates": []}
        candidate_ids.add(candidate_id)
        if not _text(item.get("topic")) or not _text(item.get("context")):
            return {"status": "invalid_request", "reason": "candidate_label_invalid", "candidates": []}
        supporting = item.get("supporting_evidence_ids", [])
        counterexamples = item.get("counterexample_evidence_ids", [])
        conflicts = item.get("conflicts_with", [])
        if any(not isinstance(group, list) for group in (supporting, counterexamples, conflicts)):
            return {"status": "invalid_request", "reason": "evidence_list_invalid", "candidates": []}
        if (len(supporting) + len(counterexamples) > MAX_EVIDENCE_IDS
                or any(not isinstance(value, str) or not _ID.fullmatch(value)
                       for value in supporting + counterexamples)
                or any(not isinstance(value, str) for value in conflicts)):
            return {"status": "invalid_request", "reason": "evidence_limit_invalid", "candidates": []}
        parsed.append({"id": candidate_id, "topic": item["topic"].strip(), "context": item["context"].strip(),
                       "supporting": supporting, "counterexamples": counterexamples, "conflicts": conflicts})
        all_ids.extend(supporting + counterexamples)
        if len(all_ids) > MAX_EVIDENCE_IDS:
            return {"status": "invalid_request", "reason": "evidence_limit_invalid", "candidates": []}
    for item in parsed:
        if any(peer not in candidate_ids or peer == item["id"] for peer in item["conflicts"]):
            return {"status": "invalid_request", "reason": "candidate_conflict_invalid", "candidates": []}

    valid: dict[str, dict[str, Any]] = {}
    for evidence_id in dict.fromkeys(all_ids):
        evidence = _load_choice(root, evidence_id)
        if evidence is not None:
            valid[evidence_id] = evidence

    # If one event is claimed for mutually exclusive candidate themes, it cannot
    # cast a vote for either side. Conflict declarations are caller-provided.
    conflict_pairs = set()
    for item in parsed:
        for other in item["conflicts"]:
            conflict_pairs.add(frozenset((item["id"], other)))
    event_candidates: dict[str, set[str]] = {}
    for item in parsed:
        for evidence_id in item["supporting"]:
            event_candidates.setdefault(evidence_id, set()).add(item["id"])
        for evidence_id in item["counterexamples"]:
            event_candidates.setdefault(evidence_id, set()).add(item["id"])
    conflict_events: set[str] = set()
    for evidence_id, attached in event_candidates.items():
        if any(pair.issubset(attached) for pair in conflict_pairs):
            conflict_events.add(evidence_id)

    results = []
    for item in parsed:
        overlap = set(item["supporting"]) & set(item["counterexamples"])
        support_ids = [value for value in item["supporting"] if value not in conflict_events and value not in overlap]
        counter_ids = [value for value in item["counterexamples"] if value not in conflict_events and value not in overlap]
        seen_ids: set[str] = set()
        seen_sources: set[str] = set()
        seen_digests: set[str] = set()
        support, support_omitted = _independent(
            support_ids, valid, seen_ids=seen_ids, seen_sources=seen_sources, seen_digests=seen_digests)
        counter, counter_omitted = _independent(
            counter_ids, valid, seen_ids=seen_ids, seen_sources=seen_sources, seen_digests=seen_digests)
        if overlap:
            support_omitted.extend(f"same_event_support_and_counter:{value}" for value in sorted(overlap))
            counter_omitted.extend(f"same_event_support_and_counter:{value}" for value in sorted(overlap))
        if conflict_events & (set(item["supporting"]) | set(item["counterexamples"])):
            markers = [f"conflicting_candidate_claim:{value}" for value in sorted(conflict_events)]
            support_omitted.extend(markers)
            counter_omitted.extend(markers)
        if counter:
            state = "counterexample_pending_revision"
        elif len(support) >= 2:
            state = "cross_event_threshold_pending_semantic_review"
        else:
            state = "candidate"
        results.append({
            "id": item["id"], "topic": item["topic"], "context": item["context"], "state": state,
            "supporting_event_ids": support, "counterexample_event_ids": counter,
            "omitted_support": support_omitted, "omitted_counterexamples": counter_omitted,
            "semantic_fit_verified": False, "stable_personality_claimed": False,
        })
    return {
        "status": "ok", "candidate_count": len(results), "verified_experience_count": len(valid),
        "provenance": "existing EXPERIENCE helper validated records and source paths; caller supplied semantic labels",
        "limitations": ["Candidate text is not evidence.", "Structural choice evidence does not prove semantic fit.",
                        "No stable personality or preference is asserted."],
        "candidates": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="JSON proposal with explicit evidence IDs")
    args = parser.parse_args()
    try:
        with args.input.open("rb") as handle:
            payload = handle.read(MAX_INPUT_BYTES + 1)
        if len(payload) > MAX_INPUT_BYTES:
            raise ValueError("input_too_large")
        request = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "invalid_request", "reason": f"input_unreadable:{type(exc).__name__}"}))
        return 2
    result = review_preferences(request)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())

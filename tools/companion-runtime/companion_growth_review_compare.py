"""Two bounded, same-input prompt comparisons for explicit owner review requests."""
from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

import companion_growth_feedback as feedback_store
import companion_growth_trial as trial_store
import companion_group_model as group_model
import companion_model as private_model
import companion_growth_reflection as model_lane
import companion_growth_store as growth

SCHEMA = {"type": "object", "properties": {"reply": {"type": "string", "minLength": 1, "maxLength": 1200}},
          "required": ["reply"], "additionalProperties": False}
SUFFIX = '\n[复盘盲测格式]只返回JSON对象{"reply":"准备说的原话"}，无其它字段；若选择安静，reply精确写[[SILENCE]]。'


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def run_comparison(request: dict[str, Any]) -> dict[str, Any]:
    """Compose both variants from the same public persona/history/current and call at most twice."""
    fb, current, history, scope = request["feedback"], request["current"], request["history"], request["scope"]
    if scope.get("kind") not in {"private", "group"}:
        raise growth.GrowthStoreError("comparison_scope_unsupported")
    persona = group_model._read_persona()
    config = private_model._read_config(model_lane.PROFILE)
    requested = f"{config.get('model', 'unknown')}/{config.get('reasoning_effort', 'unknown')}"
    base_args = dict(max_chars=private_model.MAX_PROMPT_CHARS if scope["kind"] == "private" else group_model.MAX_PROMPT_CHARS,
                     character_actions=False, internal_event=False, dialogue_state=None)
    if scope["kind"] == "group":
        base_prompt, _ = group_model.compose_prompt(persona, current, history, **base_args)
    else:
        base_prompt, _ = private_model.compose_prompt(persona, current, history, "not_attempted", **base_args)
    # Construct trial guidance in a disposable catalog. No production catalog or feedback row is written.
    with tempfile.TemporaryDirectory(prefix="nai-review-compare-") as folder:
        temp_root = Path(folder)
        catalog = growth._catalog_module()
        catalog.initialize_catalog(temp_root, scope["sessionId"], [], allowed_root=temp_root)
        fixture_scope = {**scope}
        fixture_scope["sessionId"] = "review-fixture-" + scope["sessionId"][:160]
        # The catalog identity must match the isolated scope used for these two trial helpers.
        catalog_meta = catalog._database_path(temp_root, create=False)
        del catalog_meta
        fixture_scope["sessionId"] = scope["sessionId"]
        feedback_id = fb["feedback_id"]
        fixture_payload = {k: fb[k] for k in ("feedback_id", "category", "guidance", "target", "scene", "exceptions")}
        fixture_payload.update(revision=0, source=None)
        feedback_store.save_feedback(temp_root, fixture_scope, fixture_payload, None)
        trial_store.set_trial(temp_root, fixture_scope, {"feedback_id": feedback_id, "revision": 1, "state_revision": 0, "status": "trial"})
        bundle = trial_store.build_trial_guidance(temp_root, fixture_scope)
        kwargs = dict(trial=bundle, max_chars=base_args["max_chars"], character_actions=False,
                      internal_event=False, dialogue_state=None)
        if scope["kind"] == "group":
            trial_prompt, _, assembly_status = group_model._compose_with_trial(persona, current, history, **kwargs)
        else:
            trial_prompt, _, assembly_status = private_model._compose_with_trial(persona, current, history, "not_attempted", **kwargs)
    prompts = {"base": base_prompt + SUFFIX, "trial": trial_prompt + SUFFIX}
    prompt_hashes = {name: _sha(value) for name, value in prompts.items()}
    outputs = {}
    outputs.update({k: v for k, v in request.get("existing_outputs", {}).items() if k in {"base", "trial"} and isinstance(v, str)})
    saved_hashes = request.get("existing_prompt_hashes", {})
    prior_requested = request.get("existing_model_requested")
    if outputs:
        if prior_requested != requested or any(saved_hashes.get(name) != prompt_hashes[name] for name in saved_hashes):
            raise growth.GrowthStoreError("comparison_context_changed")
    for variant in ("base", "trial"):
        if variant in outputs:
            continue
        result = model_lane._structured(prompts[variant], SCHEMA)
        if not isinstance(result, dict) or set(result) != {"reply"} or not isinstance(result["reply"], str) or not result["reply"].strip():
            raise growth.GrowthStoreError("comparison_output_invalid")
        outputs[variant] = result["reply"].strip()
        request["save_half"](variant, outputs[variant], {
            "prompt_hashes": prompt_hashes,
            "assembly": {"trial": assembly_status, "history_count": len(history), "budget_omitted": assembly_status == "omitted_by_budget"},
            "model_requested": requested, "backend": "unknown"})
    return {"outputs": outputs,
            "prompt_hashes": prompt_hashes,
            "assembly": {"trial": assembly_status, "history_count": len(history), "budget_omitted": assembly_status == "omitted_by_budget"},
            "model_requested": requested, "backend": "unknown"}

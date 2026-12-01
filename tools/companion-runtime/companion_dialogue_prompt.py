"""Final bounded text assembly shared by QQ dialogue model entries."""
import json


def acquired_self_assembly(dialogue_state, prompt):
    """Report exact prompt presence only; this is not evidence of adoption."""
    state = (dialogue_state or {}).get("acquired_self")
    if not isinstance(state, dict) or not state.get("items"):
        return {"status": (dialogue_state or {}).get("acquired_self_status", "empty"), "refs": []}
    fragment = json.dumps({"acquired_self": state}, ensure_ascii=False, separators=(",", ":"))[1:-1]
    present = fragment in prompt
    return {"status": "assembled" if present else "omitted_by_budget",
            "revision": state.get("revision"),
            "refs": [{"state_id": row.get("state_id"), "revision": row.get("revision")}
                     for row in state["items"] if isinstance(row, dict)] if present else [],
            "adoption": "unobserved"}


def assemble_dialogue_prompt(*, policy, context, context_label, history, history_label,
                             current, current_label, max_chars, max_history, dialogue_state=None):
    """Keep the current event and persona whole; evict older complete history rows."""
    fixed = f"{policy}\n\n{context_label}\n{context}\n\n"
    tail = f"\n\n{current_label}\n{json.dumps(current, ensure_ascii=False)}"
    selected = []
    seen = set()
    for row in reversed(history):
        source = row.get("source_id")
        if isinstance(source, str) and source:
            if source in seen:
                continue
            seen.add(source)
        selected.append(row)
        if len(selected) == max_history:
            break
    selected.reverse()

    state_data = {}
    for key in ("acquired_self", "purposes", "expression_habits", "mood", "interest", "tendencies"):
        if dialogue_state and dialogue_state.get(key):
            candidate = {**state_data, key: dialogue_state[key]}
            if len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))) <= 2200:
                state_data = candidate
    state_section = ""
    if state_data:
        encoded = json.dumps(state_data, ensure_ascii=False, separators=(",", ":"))
        state_section = f"[当前场景有据可用的自身状态；只在相关时通过实际选择和表达体现，不需要复述]\n{encoded}\n\n"

    def render():
        encoded = json.dumps(selected, ensure_ascii=False, separators=(",", ":"))
        return f"{fixed}{state_section}{history_label}\n{encoded}{tail}"

    prompt = render()
    while len(prompt) > max_chars and selected:
        selected.pop(0)
        prompt = render()
    if len(prompt) > max_chars and state_section:
        state_section = ""
        prompt = render()
    return prompt, selected

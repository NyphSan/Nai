"""One explicit isolated production-decider probe through the original wake CLI.

No QQ or public reader is available here. The retained catalog contains only a
synthetic public question, completed fixture material and a synthetic clue.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import sys
from unittest.mock import patch

import companion_daily_learning as daily
import companion_learning_agenda as agenda
import companion_model as model
import companion_question_revisit as revisit
import companion_wake_learning as wake
import test_companion_question_clues as fixture_module


def main(default_mode="clue"):
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--run-model", action="store_true")
    parser.add_argument("--mode", choices=("clue", "revisit"), default=default_mode)
    args = parser.parse_args()
    if not args.run_model:
        raise SystemExit("Explicit --run-model is required; no model was invoked")
    output = Path(args.output).resolve()
    outputs_root = Path(__file__).resolve().parents[2] / "outputs"
    if not output.is_relative_to(outputs_root.resolve()) or output == outputs_root.resolve():
        raise SystemExit("Probe output must be a new directory under this project's outputs")
    output.mkdir(parents=True, exist_ok=False)
    fixture = fixture_module.QuestionClueTests()
    fixture.fixture_root = output / "fixture-data"
    fixture.setUp()
    captured, actual_calls, forbidden_reads = [], [], []
    real_launch, real_stream = model.launch_cli, model._stream_cli
    real_decider = daily._production_decider
    def no_reader(*_args, **_kwargs):
        forbidden_reads.append(True)
        raise AssertionError("This decision probe must not read a URL")
    def launch(argv, work, env):
        schema = Path(argv[argv.index("--output-schema") + 1])
        (output / "schema.json").write_text(schema.read_text(encoding="utf-8"), encoding="utf-8")
        return real_launch(argv, work, env)
    def stream(proc, prompt, timeout, **kwargs):
        (output / "prompt.txt").write_text(prompt, encoding="utf-8")
        value = real_stream(proc, prompt, timeout, **kwargs)
        (output / "raw-output.txt").write_text(value, encoding="utf-8")
        return value
    def decide(material):
        if actual_calls:
            raise AssertionError("Only one model call is authorized for this probe")
        actual_calls.append(True)
        captured.append(material)
        (output / "model-input.json").write_text(json.dumps(material, ensure_ascii=False, indent=2), encoding="utf-8")
        return real_decider(material)
    try:
        with patch.object(agenda, "QUESTION_ENTITY_SEARCH_RELEASED", False), \
             patch.object(revisit, "QUESTION_REVISIT_RELEASED", args.mode == "revisit"):
            # Establish the user's reported state using the actual existing
            # producer/finish path with deterministic adapters, not a model.
            item, token, result = fixture.run_item()
            fixture.finish(item, token, result)
            agenda.record_question_progress(fixture.root, fixture.scope, item["agenda_id"],
                                            now="2026-11-28T00:02:05Z")
            fixture.setup_owner_files()
            if args.mode == "clue":
                fixture.save("可以先区分图像上看到的形状，和解释形成机制所需的光谱或运动学证据。",
                             "isolated_public_clue_20261128")
            before = fixture_module.panel.question_clues(Path(__file__).resolve().parents[2], fixture.root,
                        fixture.scope, fixture.qid, 1)[1]
            before["questions"] = fixture_module.own.list_questions(fixture.root, fixture.scope)["items"]
            before["revisits"] = revisit.list_revisits(fixture.root, fixture.scope, fixture.qid, 1)
            (output / "before.json").write_text(json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")
            stdout = StringIO()
            now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            if args.mode == "revisit":
                # A disposable fixture clock advances beyond the normal
                # interval; no production slot or scheduler is modified.
                now = max(now, "2026-11-29T00:03:00Z")
            with patch.object(sys, "argv", ["companion_wake_learning.py", "--root", str(fixture.root),
                    "--scope", json.dumps(fixture.scope), "--now", now, "--trigger-id", "wake:isolated-clue-probe"]), \
                 patch.object(daily, "_production_reader", side_effect=no_reader), \
                 patch.object(daily, "_production_decider", side_effect=decide), \
                 patch.object(wake, "_bound_chat_scopes", return_value=[]), \
                 patch.object(model, "launch_cli", side_effect=launch), \
                 patch.object(model, "_stream_cli", side_effect=stream), redirect_stdout(stdout):
                wake.main()
            result = json.loads(stdout.getvalue())
            after = fixture_module.panel.question_clues(Path(__file__).resolve().parents[2], fixture.root,
                        fixture.scope, fixture.qid, 1)[1]
            after["revisits"] = revisit.list_revisits(fixture.root, fixture.scope, fixture.qid, 1)
            summary = {"model_calls": len(actual_calls), "forbidden_reader_calls": len(forbidden_reads),
                       "probe_mode": args.mode, "fixture_clock": now,
                       "backend": "unknown", "fixture_root": str(fixture.root),
                       "wake_result": result, "panel_get": after,
                       "question_rows_unchanged": fixture.question_row()[0][7] == "open"}
            (output / "result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(summary, ensure_ascii=False))
    finally:
        fixture.tearDown()


if __name__ == "__main__":
    main()

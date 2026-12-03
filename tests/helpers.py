"""Helpers shared by unit and integration tests."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from modules import dialogue as D
from modules import i18n

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_scenarios() -> list[dict[str, Any]]:
    return json.loads((FIXTURES / "scenarios.json").read_text("utf-8"))["scenarios"]


def _no_word(state: dict[str, Any], sc: dict[str, Any]) -> str:
    """'No' in the way the scenario's patient writes (native script, or romanized for Hinglish/Tanglish)."""
    if sc.get("romanized"):
        return i18n.get_language(state["language"]).data["romanized"]["no"][0]
    return i18n.ui(state["language"], "no")


def run_scenario(engine: D.DialogueEngine, sc: dict[str, Any], *, max_steps: int = 14) -> tuple[dict[str, Any], D.Turn, list[str]]:
    """Play a scenario to the end.  Unlisted yes/no + conditions questions get 'no', other types are skipped."""
    state = D.new_state()
    engine.first_question(state)
    turn = engine.handle_message(state, sc["text"])
    asked: list[str] = []
    for _ in range(max_steps):
        q = turn.question
        if q is None:
            break
        asked.append(q["id"])
        if q["id"] in sc.get("answers", {}):
            turn = engine.handle_message(state, sc["answers"][q["id"]])
        elif q["type"] in ("yesno", "conditions"):
            turn = engine.handle_message(state, _no_word(state, sc))
        else:
            turn = engine.handle_message(state, "", choice="skip")
    return state, turn, asked

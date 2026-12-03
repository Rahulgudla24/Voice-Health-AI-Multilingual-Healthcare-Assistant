"""≥5 synthetic scenarios per language (Low / Medium / High) played through detection -> dialogue -> risk."""
import json
from collections import Counter

import pytest

from modules import dialogue as D
from modules import i18n
from tests.helpers import load_scenarios, run_scenario

SCENARIOS = load_scenarios()


@pytest.fixture(scope="module")
def engine():
    from config import Config
    return D.DialogueEngine(Config(testing=True).validate())


def test_fixture_coverage_is_balanced():
    per_lang = Counter(s["lang"] for s in SCENARIOS if not s.get("romanized"))
    assert set(per_lang) == set(i18n.supported_codes()) and min(per_lang.values()) >= 5
    for code in per_lang:
        levels = {s["expected"] for s in SCENARIOS if s["lang"] == code}
        assert levels == {"Low", "Medium", "High"}, code
    assert sum(1 for s in SCENARIOS if s.get("romanized")) >= 2
    assert len({s["id"] for s in SCENARIOS}) == len(SCENARIOS)


@pytest.mark.parametrize("sc", SCENARIOS, ids=lambda s: s["id"])
def test_scenario(engine, sc):
    state, turn, asked = run_scenario(engine, sc)
    a = turn.assessment
    assert a is not None and turn.kind in ("assessment", "emergency")
    # 1. language detected automatically and kept (no manual selection)
    assert state["language"] == sc["lang"] and turn.language == sc["lang"]
    assert state["romanized"] == bool(sc.get("romanized"))
    # 2. symptoms understood
    assert set(sc["present"]) <= set(D.present_symptoms(state))
    # 3. correct preliminary level, emergencies flagged
    assert a.level == sc["expected"]
    assert a.emergency == sc["emergency"]
    # 4. one question at a time, never repeated, within the turn budget
    assert len(asked) == len(set(asked))
    assert state["turns"] <= engine.max_turns
    # 5. the question texts shown were in the patient's language
    if not sc.get("romanized") and sc["lang"] != "en":
        for qid in asked[:3]:
            assert i18n.question_text(sc["lang"], qid) != i18n.question_text("en", qid)
    json.dumps(state)           # state is JSON serialisable (it is stored encrypted)

"""Tests for the offline CLI simulator (spec §13)."""

import json

import pytest

from voicepilot import simulate
from voicepilot.db import make_engine, make_sessionmaker
from voicepilot.repo import Repo

EXPECTED = {
    "qualify": {"qualified"},
    "form": {"callback_requested", "qualified"},
    "followup": {"callback_requested"},
    "transfer": {"transferred"},
    "callback": {"callback_requested"},
    "voicemail": {"voicemail", "unknown"},
}
CALLER_PHONE = "+15551230001"


def test_scenarios_cover_expected_outcomes():
    assert set(simulate.SCENARIOS) == set(EXPECTED)
    for name, script in simulate.SCENARIOS.items():
        assert script["utterances"], name
        assert script["replies"], name
        assert script["summary_outcome"]["outcome"] == script["expected_outcome"]
        assert script["expected_outcome"] in EXPECTED[name]


def test_cli_runs_qualify_scenario(tmp_path, capsys):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'sim.db'}"
    code = simulate.main(["--scenario", "qualify", "--db", db_url])
    assert code == 0
    out = capsys.readouterr().out
    assert "Caller:" in out
    assert "Maya:" in out
    assert "Lead:" in out
    assert "Outcome:" in out
    assert "qualified" in out
    assert "Webhook: call.completed -> 200 (signed)" in out
    assert CALLER_PHONE not in out
    assert (tmp_path / "sim.db").exists()


def test_cli_defaults_to_qualify_with_temp_db(capsys):
    assert simulate.main([]) == 0
    out = capsys.readouterr().out
    assert "Outcome:" in out
    assert "qualified" in out


async def test_unknown_scenario_raises():
    with pytest.raises(ValueError):
        await simulate.run_scenario("nope")


@pytest.mark.parametrize("name", list(EXPECTED))
async def test_every_scenario_runs_offline_and_persists_call(name, tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / f'{name}.db'}"
    script = simulate.SCENARIOS[name]

    result = await simulate.run_scenario(name, db_url)

    assert set(result) == {"call_id", "outcome", "transcript", "lead"}
    assert result["outcome"]["outcome"] in EXPECTED[name]
    assert result["outcome"] == script["summary_outcome"]
    roles = [t["role"] for t in result["transcript"]]
    assert roles == ["caller", "assistant"] * len(script["utterances"])
    assert all(t["text"] for t in result["transcript"])
    if result["lead"] is not None:
        assert result["lead"]["phone"] == "***0001"
    assert CALLER_PHONE not in json.dumps(result)

    engine = make_engine(db_url)
    try:
        async with make_sessionmaker(engine)() as session:
            repo = Repo(session)
            call = await repo.get_call(result["call_id"])
            assert call is not None
            assert call.status == "completed"
            assert call.ended_at is not None
            assert call.outcome_json == result["outcome"]
            assert call.summary == result["outcome"]["summary"]
            turns = await repo.list_turns(call.id)
            lead = await repo.get_lead(call.id)
            followups = await repo.list_followups(call.id)
            alerts = await repo.list_alerts(call.id)
            answers = await repo.list_form_answers(call.id)
    finally:
        await engine.dispose()

    assert [t.role for t in turns] == roles

    if name == "qualify":
        assert lead is not None
        assert lead.qualified is True
        assert lead.score == 100
        assert lead.phone == CALLER_PHONE  # stored in full, only masked on output
    elif name == "form":
        assert lead is None
        assert len(answers) == 7
        assert all(row.form_id == "home_care_intake" for row in answers)
        assert len(followups) == 1
        assert followups[0].status == "scheduled"
    elif name == "followup":
        assert len(followups) == 1
        assert followups[0].status == "scheduled"
        assert followups[0].reason
    elif name == "transfer":
        assert call.transfer_requested is True
        assert len(alerts) == 1
        assert alerts[0].kind == "urgent_help"
        assert alerts[0].status == "sent"
    elif name == "callback":
        assert len(followups) == 1
        assert len(answers) == 0
    elif name == "voicemail":
        assert lead is None
        assert followups == []
        assert alerts == []

from __future__ import annotations

import json

from worker.hermes import HermesError
from worker.mission_dlp import inspect_reply
from worker.mission_evaluator import (
    MAX_REPLY_TEXT_CHARS,
    MissionEvaluator,
    build_mission_prompt,
    parse_evaluation_response,
)
from worker.missions import Mission, MissionHistoryEntry


def _sample_mission(allowed_facts: tuple[str, ...] = ()) -> Mission:
    return Mission(
        mission_id="m-test0001",
        profile="admin",
        channel="messaging",
        target_chat_id="chat-456",
        target_label="Retail Store",
        objective="Check whether running shoe size 41 is in stock",
        allowed_facts=allowed_facts,
        done_criteria="Store confirms availability and price",
        history=(
            MissionHistoryEntry(
                role="outbound",
                text="Hi, do you have model X in size 41?",
                ts="2026-06-15T12:00:00Z",
            ),
        ),
        created_at="2026-06-15T12:00:00Z",
        updated_at="2026-06-15T12:00:00Z",
    )


# --- DLP Filter Tests ---


def test_dlp_allows_benign_reply_and_explicitly_allowed_facts():
    res = inspect_reply(
        "Thanks! Size 41 works. My postal code is 01001-000 and price R$ 389,90 is fine.",
        ["Size: 41", "Postal code: 01001-000"],
    )
    assert res.ok is True
    assert res.violations == ()


def test_dlp_blocks_cpf_unless_in_allowed_facts():
    blocked = inspect_reply("My CPF is 123.456.789-01.", [])
    assert blocked.ok is False
    assert "cpf" in blocked.violations

    allowed = inspect_reply("My CPF is 123.456.789-01.", ["CPF: 123.456.789-01"])
    assert allowed.ok is True


def test_dlp_blocks_cnpj_email_phone_and_card_unless_allowed():
    cnpj = inspect_reply("Company CNPJ 12.345.678/0001-99", [])
    assert not cnpj.ok and "cnpj" in cnpj.violations

    email = inspect_reply("Send invoice to buyer@example.com", [])
    assert not email.ok and "email" in email.violations
    email_ok = inspect_reply("Send invoice to buyer@example.com", ["Email: buyer@example.com"])
    assert email_ok.ok is True

    phone = inspect_reply("Call me at (11) 91234-5678", [])
    assert not phone.ok and "phone" in phone.violations
    phone_ok = inspect_reply("Call me at (11) 91234-5678", ["Phone: 11 91234-5678"])
    assert phone_ok.ok is True

    # Luhn-valid test card number (standard synthetic test prefix)
    card = inspect_reply("Use card 4111-1111-1111-1111 please", [])
    assert not card.ok and "payment_card" in card.violations


def test_dlp_blocks_pix_key_and_payment_commitment_keywords():
    uuid_key = inspect_reply(
        "Key is 123e4567-e89b-12d3-a456-426614174000",
        [],
    )
    assert not uuid_key.ok and "pix_key" in uuid_key.violations

    commit_pt = inspect_reply("Pode fechar a compra e gerar o boleto", [])
    assert not commit_pt.ok and "payment_commitment" in commit_pt.violations

    commit_en = inspect_reply("Please confirm the purchase now", [])
    assert not commit_en.ok and "payment_commitment" in commit_en.violations


# --- Evaluator Prompt & Strict Parsing Tests ---


def test_prompt_contains_only_mission_fields_and_allowed_facts():
    mission = _sample_mission(allowed_facts=("Size: 41", "Budget: under 400"))
    prompt = build_mission_prompt(mission, ["Yes we have size 41 in stock."])
    assert "OBJECTIVE: Check whether running shoe size 41 is in stock" in prompt
    assert "- Size: 41" in prompt
    assert "- Budget: under 400" in prompt
    assert "Yes we have size 41 in stock." in prompt
    assert "Do NOT call any tools" in prompt


def test_parse_valid_actions_including_code_fence():
    r1 = parse_evaluation_response(json.dumps({"action": "reply", "reply_text": "What is the price?"}))
    assert r1.action == "reply" and r1.reply_text == "What is the price?"
    assert r1.fallback_reason is None

    fenced = '```json\n{"action": "wait"}\n```'
    r2 = parse_evaluation_response(fenced)
    assert r2.action == "wait" and r2.fallback_reason is None

    r3 = parse_evaluation_response(
        json.dumps({"action": "ask_owner", "question": "Do you accept blue color?"})
    )
    assert r3.action == "ask_owner" and r3.question == "Do you accept blue color?"

    r4 = parse_evaluation_response(
        json.dumps({"action": "close", "close_reason": "goal_met", "summary": "Confirmed size 41 at 399."})
    )
    assert r4.action == "close" and r4.close_reason == "goal_met"
    assert r4.summary == "Confirmed size 41 at 399."


def test_parse_malformed_or_invalid_outputs_fail_closed_to_ask_owner():
    cases = [
        "",
        "not json at all",
        "[]",
        json.dumps({"action": "send_money"}),
        json.dumps({"action": "reply", "reply_text": ""}),
        json.dumps({"action": "reply", "reply_text": "x" * (MAX_REPLY_TEXT_CHARS + 1)}),
        json.dumps({"action": "ask_owner"}),
        json.dumps({"action": "close", "close_reason": "unknown", "summary": "x"}),
        json.dumps({"action": "close", "close_reason": "goal_met", "summary": ""}),
    ]
    for raw in cases:
        decision = parse_evaluation_response(raw)
        assert decision.action == "ask_owner"
        assert decision.fallback_reason is not None
        assert decision.reply_text is None


class _FakeHermesClient:
    def __init__(self, response: str | Exception) -> None:
        self._response = response
        self.calls: list[dict] = []

    def chat(self, *, text: str, session_id: str, session_key: str, context=None) -> str:
        self.calls.append(
            {"text": text, "session_id": session_id, "session_key": session_key, "context": context}
        )
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


class _FakeRouter:
    def __init__(self, client: _FakeHermesClient) -> None:
        self._client = client

    def client_for(self, profile: str) -> _FakeHermesClient:
        return self._client


def test_evaluator_uses_ephemeral_isolated_session_and_handles_hermes_error():
    mission = _sample_mission()
    ok_client = _FakeHermesClient(json.dumps({"action": "wait"}))
    evaluator = MissionEvaluator(_FakeRouter(ok_client))
    d1 = evaluator.evaluate(mission, ["Checking stock..."])
    d2 = evaluator.evaluate(mission, ["Still checking..."])
    assert d1.action == "wait" and d2.action == "wait"
    assert len(ok_client.calls) == 2
    assert ok_client.calls[0]["context"] is None
    assert ok_client.calls[0]["session_id"] != ok_client.calls[1]["session_id"]
    assert ok_client.calls[0]["session_id"].startswith("mission-eval-m-test0001-")

    err_client = _FakeHermesClient(HermesError("hermes returned HTTP 500", status_code=500))
    err_eval = MissionEvaluator(_FakeRouter(err_client))
    fallback = err_eval.evaluate(mission, ["Hello"])
    assert fallback.action == "ask_owner"
    assert fallback.fallback_reason == "hermes_error"

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import List

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.config import GDMADSettings
from debate.debate_engine import DebateEngine
from group.group_manager import GroupManager
from main import app
from models.llm import LLMClient
from utils.parser import (
    normalize_answer_key,
    parse_critic_response,
    parse_solver_response,
    tally_majority_votes,
)


class StubLLMClient(LLMClient):
    """Deterministic stub LLM client for unit testing without network calls."""

    def __init__(self, responder):
        super().__init__(GDMADSettings(use_mock_llm=True), force_mock=True)
        self.responder = responder
        self.recorded_prompts: List[str] = []

    def generate_with_usage(self, prompt: str, temperature=None, max_tokens=None):
        self.recorded_prompts.append(prompt)
        content = self.responder(prompt)
        usage = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}
        with self._lock:
            self.api_calls += 1
            self.prompt_tokens += 10
            self.completion_tokens += 10
            self.total_tokens += 20
        return content, usage


def test_parser_and_majority_voting():
    raw = '<think>internal</think>\n```json\n{"answer": "120", "reason": "15 x 8 = 120"}\n```'
    parsed = parse_solver_response(raw)
    assert parsed["answer"] == "120"
    assert "120" in parsed["reason"]

    assert normalize_answer_key("120.0") == "120"
    assert normalize_answer_key("Answer: 120.") == "120"

    voting = tally_majority_votes([
        {"answer": "120", "reason": "15*8=120", "status": "completed"},
        {"answer": "120.0", "reason": "10*8 + 5*8 = 120", "status": "completed"},
        {"answer": "118", "reason": "slip", "status": "completed"},
    ])
    assert normalize_answer_key(voting["majority_answer"]) == "120"
    assert voting["confidence"] == "High"
    assert len(voting["vote_counts"]) == 2
    assert voting["vote_counts"][0]["votes"] == 2
    assert voting["vote_counts"][1]["votes"] == 1


def test_group1_independent_solving_and_partial_failure():
    def responder(prompt: str) -> str:
        # Ensure Group 1 agents never receive another agent's answer
        assert "120" not in prompt
        if "Agent 1 (IO Agent)" in prompt:
            return json.dumps({"answer": "42", "reason": "6 * 7 = 42"})
        if "Agent 2 (CCoT Agent)" in prompt:
            raise RuntimeError("Simulated Agent 2 timeout")
        if "Agent 3 (DDCoT Agent)" in prompt:
            return json.dumps({"answer": "42", "reason": "6 groups of 7 = 42"})
        return "{}"

    llm = StubLLMClient(responder)
    gm = GroupManager(1, llm)
    events = []
    res = gm.run_round_with_trace("What is 6 * 7?", emit=events.append)

    assert res["final_answer"] == "42"
    assert res["confidence"] == "High"
    assert any(a["status"] == "error" for a in res["agents"])
    event_types = [e["type"] for e in events]
    assert "agent_started" in event_types
    assert "agent_completed" in event_types
    assert "group_round_completed" in event_types


def test_group2_generate_critique_revise_and_partial_critic_failure():
    def responder(prompt: str) -> str:
        if "revising your initial answer" in prompt:
            assert "15 x 8 is 120, not 118." in prompt
            return json.dumps({"final_answer": "120", "reason": "Fixed based on Critic 1 feedback.", "confidence": "High"})
        if "Agent 1 (IO Agent)" in prompt:
            return json.dumps({"answer": "118", "reason": "Initial estimate"})
        if "You are Agent 2 (Critic)" in prompt:
            return json.dumps({"has_issue": True, "issue": "15 x 8 is 120, not 118.", "suggested_answer": "120"})
        if "You are Agent 3 (Critic)" in prompt:
            raise RuntimeError("Critic 2 transient error")
        return "{}"

    llm = StubLLMClient(responder)
    gm = GroupManager(2, llm)
    events = []
    res = gm.run_round_with_trace("What is 15 x 8?", emit=events.append)

    assert res["initial"]["answer"] == "118"
    assert res["critics"][0]["status"] == "completed"
    assert res["critics"][1]["status"] == "error"
    assert res["final_answer"] == "120"
    event_types = [e["type"] for e in events]
    assert event_types.count("agent_started") == 4
    assert event_types.count("agent_completed") == 4
    assert event_types[-1] == "group_round_completed"
    steps = [e.get("step") for e in events if e["type"] == "agent_completed"]
    assert steps[0] == "initial"
    assert set(steps[1:3]) == {"critic_1", "critic_2"}
    assert steps[3] == "revise"


def test_full_engine_mock_workflow_and_judge():
    llm = LLMClient(GDMADSettings(use_mock_llm=True), force_mock=True)
    engine = DebateEngine(llm)
    events = []
    result = engine.run_with_trace("What is 15 × 8?", emit=events.append)

    assert result["mode"] == "mock"
    assert result["group1"]["final_answer"] == "120"
    assert result["group2"]["initial"]["answer"] == "118"
    assert result["group2"]["final_answer"] == "120"
    assert result["judge"]["final_answer"] == "120"
    assert result["leader_answer"] == "120"

    event_types = [e["type"] for e in events]
    assert event_types[0] == "question_received"
    assert "evaluation_completed" in event_types
    assert "winner_selected" in event_types
    assert event_types[-1] == "final_answer"


def test_fastapi_endpoints_json_and_ndjson_stream():
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    assert "G-DMAD" in home.text
    assert "Independent Solving" in home.text
    assert "Critique" in home.text
    assert "Final Evaluation (Judge)" in home.text
    assert "Final Output" in home.text

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    bad = client.post("/debate", json={"question": "   ", "mode": "mock"})
    assert bad.status_code == 400

    res = client.post("/debate", json={"question": "What is 15 × 8?", "mode": "mock"})
    assert res.status_code == 200
    data = res.json()
    assert data["mode"] == "mock"
    assert data["final_answer"] == "120"
    assert data["leader_answer"] == "120"
    assert data["group1"]["confidence"] == "High"
    assert data["group2"]["final_answer"] == "120"

    stream_res = client.post(
        "/debate",
        json={"question": "What is 25 * 4?", "mode": "mock"},
        headers={"Accept": "application/x-ndjson"},
    )
    assert stream_res.status_code == 200
    lines = [json.loads(line) for line in stream_res.text.splitlines() if line.strip()]
    types = [item["type"] for item in lines]
    assert "question_received" in types
    assert "group_round_completed" in types
    assert "evaluation_completed" in types
    assert "winner_selected" in types
    assert types[-1] == "complete"
    assert lines[-1]["result"]["final_answer"] == "100"

    css_res = client.get("/static/style.css")
    js_res = client.get("/static/app.js")
    assert css_res.status_code == 200
    assert js_res.status_code == 200


def test_majority_vote_three_way_tie_and_group2_revision_fallback():
    tie_voting = tally_majority_votes([
        {"answer": "A", "reason": "short", "status": "completed"},
        {"answer": "B", "reason": "a much more detailed explanation", "status": "completed"},
        {"answer": "C", "reason": "brief", "status": "completed"},
    ])
    assert tie_voting["is_tie"] is True
    assert tie_voting["confidence"] == "Low"
    assert tie_voting["majority_answer"] == "B"

    def failing_revise_responder(prompt: str) -> str:
        if "revising your initial answer" in prompt:
            raise RuntimeError("Revision model unavailable")
        if "Agent 1 (IO Agent)" in prompt:
            return json.dumps({"answer": "50", "reason": "Initial attempt"})
        if "You are Agent 2 (Critic)" in prompt:
            return json.dumps({"has_issue": True, "issue": "Verify multiplication step.", "suggested_answer": "50"})
        if "You are Agent 3 (Critic)" in prompt:
            return json.dumps({"has_issue": False, "issue": "Confirmed.", "suggested_answer": "50"})
        return "{}"

    gm = GroupManager(2, StubLLMClient(failing_revise_responder))
    res = gm.run_round_with_trace("What is 5 * 10?")
    assert res["final_answer"] == "50"
    assert res["revised"]["status"] == "fallback"
    assert res["confidence"] == "Medium"


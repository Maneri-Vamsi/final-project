from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from langchain_core.prompts import PromptTemplate

from agents.ccot_agent import CCoTAgent
from agents.ddcot_agent import DDCoTAgent
from agents.io_agent import IOAgent
from memory.context import GroupContext
from models.llm import LLMClient
from utils.logger import get_logger
from utils.parser import (
    extract_json_data,
    normalize_answer_key,
    parse_critic_response,
    parse_solver_response,
    tally_majority_votes,
)

_logger = get_logger(__name__)
_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


class GroupManager:
    def __init__(self, group_index: int, llm: LLMClient):
        self.group_index = group_index
        self.llm = llm
        self.context = GroupContext(group_index)
        self.io_agent = IOAgent(llm)
        self.ccot_agent = CCoTAgent(llm)
        self.ddcot_agent = DDCoTAgent(llm)

        self._critic_template = PromptTemplate(
            input_variables=["critic_role", "question", "initial_answer", "initial_reason"],
            template=(_PROMPTS_DIR / "critic_prompt.txt").read_text(encoding="utf-8"),
        )
        self._revise_template = PromptTemplate(
            input_variables=[
                "question",
                "initial_answer",
                "initial_reason",
                "critic_1_name",
                "critic_1_issue",
                "critic_1_suggestion",
                "critic_2_name",
                "critic_2_issue",
                "critic_2_suggestion",
            ],
            template=(_PROMPTS_DIR / "revise_prompt.txt").read_text(encoding="utf-8"),
        )

    def reset_agents_usage(self) -> None:
        self.io_agent.reset_usage()
        self.ccot_agent.reset_usage()
        self.ddcot_agent.reset_usage()

    def get_agents_usage(self) -> Dict[str, dict]:
        return {
            "IO_Agent": dict(self.io_agent.token_usage),
            "CCoT_Agent": dict(self.ccot_agent.token_usage),
            "DDCoT_Agent": dict(self.ddcot_agent.token_usage),
        }

    def run_round(self, question: str, round_number: int = 1, leader_answer: Optional[str] = None) -> Dict[str, Any]:
        return self.run_round_with_trace(question, round_number, leader_answer, emit=None)

    def run_round_with_trace(
        self,
        question: str,
        round_number: int = 1,
        leader_answer: Optional[str] = None,
        emit: Optional[Callable[[dict], None]] = None,
    ) -> Dict[str, Any]:
        if self.group_index == 1:
            return self._run_group1_self_consistency(question, round_number, emit)
        return self._run_group2_critic_revise(question, round_number, emit)

    def _run_group1_self_consistency(
        self,
        question: str,
        round_number: int,
        emit: Optional[Callable[[dict], None]],
    ) -> Dict[str, Any]:
        """Group 1: Independent Solving (IO, CCoT, DDCoT in parallel) + Majority Voting."""
        agent_specs = [
            ("io", "IO_Agent", "Agent 1 (IO Agent)", self.io_agent, lambda: self.io_agent.run(question, round_number, "Independent solving mode.")),
            ("ccot", "CCoT_Agent", "Agent 2 (CCoT Agent)", self.ccot_agent, lambda: self.ccot_agent.run(question, round_number, "Independent solving mode.", "{}")),
            ("ddcot", "DDCoT_Agent", "Agent 3 (DDCoT Agent)", self.ddcot_agent, lambda: self.ddcot_agent.run(question, round_number, "Independent solving mode.", "None")),
        ]

        agent_results_map: Dict[str, Dict[str, Any]] = {}

        def run_single(spec):
            agent_key, agent_id, display_name, agent_obj, runner = spec
            if emit:
                emit({
                    "type": "agent_started",
                    "group_index": 1,
                    "round_number": round_number,
                    "agent_name": agent_id,
                    "token_usage": self.llm.get_usage(),
                    "agent_token_usage": dict(agent_obj.token_usage),
                })
            try:
                raw_output = runner()
                parsed = parse_solver_response(raw_output)
                self.context.append(agent_id, f"Answer: {parsed['answer']} | Reason: {parsed['reason']}")
                result_obj = {
                    "agent_key": agent_key,
                    "agent_name": agent_id,
                    "display_name": display_name,
                    "status": "completed",
                    "answer": parsed["answer"],
                    "reason": parsed["reason"],
                    "raw": parsed["raw"],
                    "token_usage": dict(agent_obj.last_token_usage),
                }
            except Exception as exc:
                _logger.warning("Group 1 %s failed: %s", agent_id, exc)
                result_obj = {
                    "agent_key": agent_key,
                    "agent_name": agent_id,
                    "display_name": display_name,
                    "status": "error",
                    "answer": "",
                    "reason": f"Agent encountered an error: {exc}",
                    "error": str(exc),
                    "token_usage": dict(agent_obj.last_token_usage),
                }

            display_text = (
                f"Answer: {result_obj['answer']} — {result_obj['reason']}"
                if result_obj["status"] == "completed"
                else result_obj["reason"]
            )
            if emit:
                emit({
                    "type": "agent_completed",
                    "group_index": 1,
                    "round_number": round_number,
                    "agent_name": agent_id,
                    "answer": display_text,
                    "parsed_answer": result_obj["answer"],
                    "parsed_reason": result_obj["reason"],
                    "status": result_obj["status"],
                    "token_usage": self.llm.get_usage(),
                    "agent_token_usage": dict(agent_obj.token_usage),
                    "agent_last_token_usage": dict(agent_obj.last_token_usage),
                })
            return agent_key, result_obj

        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(run_single, spec) for spec in agent_specs]
            for fut in as_completed(futures):
                key, res = fut.result()
                agent_results_map[key] = res

        ordered_agents = [agent_results_map[k] for k in ("io", "ccot", "ddcot")]
        voting = tally_majority_votes(ordered_agents)
        final_answer = voting["majority_answer"]
        confidence = voting["confidence"]

        vote_lines = [f"{v['answer']} = {v['votes']} vote{'s' if v['votes'] != 1 else ''}" for v in voting["vote_counts"]]
        winning_reasons = [
            f"{a['display_name']}: {a['reason']}"
            for a in ordered_agents
            if a["status"] == "completed" and normalize_answer_key(a["answer"]) == normalize_answer_key(final_answer)
        ]
        reasoning_summary = (
            f"Majority vote ({', '.join(vote_lines)}). "
            + (" ".join(winning_reasons[:2]) if winning_reasons else "Selected top-voted independent answer.")
        )

        group_answer_text = (
            f"Self-Consistency Majority Vote: {final_answer} (Confidence: {confidence}) | "
            f"Votes: {', '.join(vote_lines)}"
        )
        self.context.append("Group_1_Majority", group_answer_text)

        summary = {
            "group_index": 1,
            "algorithm": "Self-Consistency (Independent Answers + Majority Voting)",
            "agents": ordered_agents,
            "vote_counts": voting["vote_counts"],
            "final_answer": final_answer,
            "confidence": confidence,
            "is_tie": voting["is_tie"],
            "reasoning_summary": reasoning_summary,
            "io_answer": ordered_agents[0]["answer"] or ordered_agents[0]["reason"],
            "ccot_answer": ordered_agents[1]["answer"] or ordered_agents[1]["reason"],
            "ddcot_answer": ordered_agents[2]["answer"] or ordered_agents[2]["reason"],
            "group_answer": group_answer_text,
            "agents_token_usage": self.get_agents_usage(),
        }

        if emit:
            emit({
                "type": "group_round_completed",
                "group_index": 1,
                "round_number": round_number,
                "group_answer": group_answer_text,
                "final_answer": final_answer,
                "confidence": confidence,
                "vote_counts": voting["vote_counts"],
                "agent_answers": {
                    "IO_Agent": summary["io_answer"],
                    "CCoT_Agent": summary["ccot_answer"],
                    "DDCoT_Agent": summary["ddcot_answer"],
                },
                "agents_token_usage": self.get_agents_usage(),
                "token_usage": self.llm.get_usage(),
            })

        return summary

    def _run_group2_critic_revise(
        self,
        question: str,
        round_number: int,
        emit: Optional[Callable[[dict], None]],
    ) -> Dict[str, Any]:
        """Group 2: Generate (Initial Solver) -> Critique (2 Critics) -> Revise."""
        # Step 1: Initial Answer (Agent 1 Solver -> mapped to IO_Agent slot)
        if emit:
            emit({
                "type": "agent_started",
                "group_index": 2,
                "round_number": round_number,
                "agent_name": "IO_Agent",
                "step": "initial",
                "token_usage": self.llm.get_usage(),
                "agent_token_usage": dict(self.io_agent.token_usage),
            })

        initial_status = "completed"
        initial_error = None
        try:
            init_ctx = "Group 2 Initial Solver" if self.llm.use_mock else "none"
            raw_initial = self.io_agent.run(question, round_number, init_ctx)
            initial_parsed = parse_solver_response(raw_initial)
        except Exception as exc:
            _logger.warning("Group 2 initial solver failed: %s", exc)
            initial_status = "error"
            initial_error = str(exc)
            initial_parsed = {
                "answer": "Initial solver failed",
                "reason": f"Solver encountered an error: {exc}",
                "raw": "",
            }

        initial_obj = {
            "agent_name": "Agent 1 (Solver)",
            "status": initial_status,
            "answer": initial_parsed["answer"],
            "reason": initial_parsed["reason"],
            "error": initial_error,
            "token_usage": dict(self.io_agent.last_token_usage),
        }
        self.context.append("Initial_Solver", f"Answer: {initial_obj['answer']} | Reason: {initial_obj['reason']}")

        if emit:
            emit({
                "type": "agent_completed",
                "group_index": 2,
                "round_number": round_number,
                "agent_name": "IO_Agent",
                "step": "initial",
                "answer": f"Initial Answer: {initial_obj['answer']} — {initial_obj['reason']}",
                "parsed_answer": initial_obj["answer"],
                "parsed_reason": initial_obj["reason"],
                "status": initial_status,
                "token_usage": self.llm.get_usage(),
                "agent_token_usage": dict(self.io_agent.token_usage),
                "agent_last_token_usage": dict(self.io_agent.last_token_usage),
            })

        # Step 2: Two Independent Critics (CCoT_Agent & DDCoT_Agent slots)
        critic_specs = [
            (1, "Agent 2 (Critic)", "CCoT_Agent", self.ccot_agent),
            (2, "Agent 3 (Critic)", "DDCoT_Agent", self.ddcot_agent),
        ]
        critics_map: Dict[int, Dict[str, Any]] = {}

        def run_critic(spec):
            critic_idx, critic_name, agent_id, agent_obj = spec
            if emit:
                emit({
                    "type": "agent_started",
                    "group_index": 2,
                    "round_number": round_number,
                    "agent_name": agent_id,
                    "step": f"critic_{critic_idx}",
                    "token_usage": self.llm.get_usage(),
                    "agent_token_usage": dict(agent_obj.token_usage),
                })
            try:
                prompt = self._critic_template.format(
                    critic_role=critic_name,
                    question=question,
                    initial_answer=initial_obj["answer"],
                    initial_reason=initial_obj["reason"],
                )
                raw_critic = agent_obj.run_raw_prompt(prompt)
                parsed_critic = parse_critic_response(raw_critic)
                critic_res = {
                    "critic_index": critic_idx,
                    "agent_key": agent_id,
                    "agent_name": critic_name,
                    "status": "completed",
                    "has_issue": parsed_critic["has_issue"],
                    "issue": parsed_critic["issue"],
                    "suggested_answer": parsed_critic["suggested_answer"],
                    "token_usage": dict(agent_obj.last_token_usage),
                }
            except Exception as exc:
                _logger.warning("Group 2 %s failed: %s", critic_name, exc)
                critic_res = {
                    "critic_index": critic_idx,
                    "agent_key": agent_id,
                    "agent_name": critic_name,
                    "status": "error",
                    "has_issue": False,
                    "issue": f"Critic unavailable: {exc}",
                    "suggested_answer": "",
                    "error": str(exc),
                    "token_usage": dict(agent_obj.last_token_usage),
                }

            self.context.append(critic_name, critic_res["issue"])
            if emit:
                emit({
                    "type": "agent_completed",
                    "group_index": 2,
                    "round_number": round_number,
                    "agent_name": agent_id,
                    "step": f"critic_{critic_idx}",
                    "answer": f"Critique: {critic_res['issue']}",
                    "issue": critic_res["issue"],
                    "suggested_answer": critic_res["suggested_answer"],
                    "has_issue": critic_res["has_issue"],
                    "status": critic_res["status"],
                    "token_usage": self.llm.get_usage(),
                    "agent_token_usage": dict(agent_obj.token_usage),
                    "agent_last_token_usage": dict(agent_obj.last_token_usage),
                })
            return critic_idx, critic_res

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(run_critic, spec) for spec in critic_specs]
            for fut in as_completed(futures):
                c_idx, c_res = fut.result()
                critics_map[c_idx] = c_res

        critics = [critics_map[1], critics_map[2]]

        # Step 3: Revise (Agent 1 Revises -> updates Revise slot)
        if emit:
            emit({
                "type": "agent_started",
                "group_index": 2,
                "round_number": round_number,
                "agent_name": "IO_Agent",
                "step": "revise",
                "token_usage": self.llm.get_usage(),
                "agent_token_usage": dict(self.io_agent.token_usage),
            })

        revised_status = "completed"
        revised_error = None
        revised_confidence = "High"
        last_step_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        critics_found_no_issues = (
            initial_status == "completed"
            and all(c["status"] == "completed" and not c["has_issue"] for c in critics)
        )
        if critics_found_no_issues:
            rev_answer = initial_obj["answer"]
            rev_reason = "Verified by both critics (no issues found)."
            revised_confidence = "High"
        else:
            try:
                revise_prompt = self._revise_template.format(
                    question=question,
                    initial_answer=initial_obj["answer"],
                    initial_reason=initial_obj["reason"],
                    critic_1_name=critics[0]["agent_name"],
                    critic_1_issue=critics[0]["issue"],
                    critic_1_suggestion=critics[0].get("suggested_answer") or "None",
                    critic_2_name=critics[1]["agent_name"],
                    critic_2_issue=critics[1]["issue"],
                    critic_2_suggestion=critics[1].get("suggested_answer") or "None",
                )
                raw_revise = self.io_agent.run_raw_prompt(revise_prompt)
                last_step_usage = dict(self.io_agent.last_token_usage)
                data = extract_json_data(raw_revise)
                if isinstance(data, dict) and (data.get("final_answer") or data.get("answer")):
                    rev_answer = str(data.get("final_answer") or data.get("answer")).strip()
                    rev_reason = str(data.get("reason") or data.get("reasoning") or "Revised after critic feedback.").strip()
                    conf_val = str(data.get("confidence") or "High").strip().title()
                    revised_confidence = conf_val if conf_val in ("High", "Medium", "Low") else "High"
                else:
                    parsed_rev = parse_solver_response(raw_revise)
                    rev_answer = parsed_rev["answer"]
                    rev_reason = parsed_rev["reason"]
                    conf_match = None
                    for line in str(raw_revise).splitlines():
                        if line.strip().lower().startswith("confidence:"):
                            conf_match = line.split(":", 1)[1].strip().title()
                            break
                    if conf_match in ("High", "Medium", "Low"):
                        revised_confidence = conf_match
                    else:
                        revised_confidence = "High" if all(c["status"] == "completed" for c in critics) else "Medium"
            except Exception as exc:
                _logger.warning("Group 2 revision failed: %s", exc)
                revised_status = "fallback"
                revised_error = str(exc)
                suggested = next((c["suggested_answer"] for c in critics if c.get("suggested_answer")), "")
                rev_answer = suggested if (initial_status == "error" and suggested) else initial_obj["answer"]
                rev_reason = f"Used fallback answer because revision encountered an error: {exc}"
                revised_confidence = "Low" if initial_status == "error" else "Medium"

        if all(c["status"] == "error" for c in critics) and revised_confidence == "High":
            revised_confidence = "Medium"

        revised_obj = {
            "agent_name": "Agent 1 (Revises)",
            "status": revised_status,
            "final_answer": rev_answer,
            "reason": rev_reason,
            "error": revised_error,
            "token_usage": last_step_usage,
        }
        self.context.append("Revised_Answer", f"Final Answer: {rev_answer} | Reason: {rev_reason}")

        if emit:
            emit({
                "type": "agent_completed",
                "group_index": 2,
                "round_number": round_number,
                "agent_name": "IO_Agent",
                "step": "revise",
                "answer": f"Revised: {rev_answer} (Initial: {initial_obj['answer']}) — {rev_reason}",
                "parsed_answer": rev_answer,
                "parsed_reason": rev_reason,
                "status": revised_status,
                "token_usage": self.llm.get_usage(),
                "agent_token_usage": dict(self.io_agent.token_usage),
                "agent_last_token_usage": last_step_usage,
            })

        reasoning_summary = (
            f"Initial: {initial_obj['answer']}. "
            f"Critics: {critics[0]['issue']} | {critics[1]['issue']} "
            f"Revised: {rev_reason}"
        )
        group_answer_text = (
            f"Critic & Revise Final Answer: {rev_answer} (Confidence: {revised_confidence}) | "
            f"Initial: {initial_obj['answer']} -> Revised: {rev_answer} ({rev_reason})"
        )

        summary = {
            "group_index": 2,
            "algorithm": "Generate -> Critique -> Revise (Short Debate)",
            "initial": initial_obj,
            "critics": critics,
            "revised": revised_obj,
            "final_answer": rev_answer,
            "confidence": revised_confidence,
            "reasoning_summary": reasoning_summary,
            "io_answer": f"Initial: {initial_obj['answer']} -> Revised: {rev_answer}",
            "ccot_answer": critics[0]["issue"],
            "ddcot_answer": critics[1]["issue"],
            "group_answer": group_answer_text,
            "agents_token_usage": self.get_agents_usage(),
        }

        if emit:
            emit({
                "type": "group_round_completed",
                "group_index": 2,
                "round_number": round_number,
                "group_answer": group_answer_text,
                "final_answer": rev_answer,
                "confidence": revised_confidence,
                "initial": initial_obj,
                "critics": critics,
                "revised": revised_obj,
                "agent_answers": {
                    "IO_Agent": summary["io_answer"],
                    "CCoT_Agent": summary["ccot_answer"],
                    "DDCoT_Agent": summary["ddcot_answer"],
                },
                "agents_token_usage": self.get_agents_usage(),
                "token_usage": self.llm.get_usage(),
            })

        return summary

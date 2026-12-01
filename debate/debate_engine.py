from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional

from group.group_manager import GroupManager
from leader.leader_selector import LeaderSelector
from leader.meta_evaluator import MetaEvaluator
from models.llm import LLMClient


class DebateEngine:
    def __init__(self, llm: LLMClient, groups: int = 2, rounds: int = 1):
        self.llm = llm
        self.groups = max(2, groups)
        self.rounds = 1  # Two-group parallel + Judge workflow executes in a single coordinated pass
        self.group_managers: List[GroupManager] = [GroupManager(i + 1, llm) for i in range(2)]
        self.meta_evaluator = MetaEvaluator(llm)
        self.leader_selector = LeaderSelector()
        self._emit_lock = threading.Lock()

    def run(self, question: str) -> str:
        result = self.run_with_trace(question)
        return str(result.get("leader_answer", ""))

    def _thread_safe_emit(self, emit: Optional[Callable[[dict], None]], event: dict) -> None:
        """Emit an event with thread safety."""
        if emit:
            with self._emit_lock:
                emit(event)

    def run_with_trace(
        self,
        question: str,
        emit: Optional[Callable[[dict], None]] = None,
    ) -> Dict[str, Any]:
        self.llm.reset_usage()
        self.meta_evaluator.reset_usage()
        for manager in self.group_managers:
            manager.reset_agents_usage()

        mode = "mock" if self.llm.use_mock else "live"
        groups_snapshot = [
            {
                "group_index": 1,
                "name": "Group 1: Independent Solving + Majority Voting",
                "algorithm": "Self-Consistency (Independent Answers)",
                "agents": ["IO_Agent", "CCoT_Agent", "DDCoT_Agent"],
            },
            {
                "group_index": 2,
                "name": "Group 2: Critic & Revise (Short Debate)",
                "algorithm": "Generate -> Critique -> Revise",
                "agents": ["IO_Agent", "CCoT_Agent", "DDCoT_Agent"],
            },
        ]

        safe_emit = (lambda e: self._thread_safe_emit(emit, e)) if emit else None

        if safe_emit:
            safe_emit({
                "type": "question_received",
                "question": question,
                "token_usage": self.llm.get_usage(),
            })
            safe_emit({
                "type": "stage_update",
                "stage": "Initializing Agents",
                "status": "running",
            })
            safe_emit({
                "type": "agents_initialized",
                "groups": groups_snapshot,
                "total_groups": 2,
                "total_agents": 6,
                "total_rounds": 1,
            })
            safe_emit({
                "type": "stage_update",
                "stage": "Group Formation",
                "status": "completed",
                "groups": groups_snapshot,
            })
            safe_emit({
                "type": "round_started",
                "round_number": 1,
                "stage": "Generating Independent Agent Reasoning",
                "token_usage": self.llm.get_usage(),
            })

        group_results_map: Dict[int, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {
                executor.submit(manager.run_round_with_trace, question, 1, None, safe_emit): manager
                for manager in self.group_managers
            }
            for future in as_completed(futures):
                manager = futures[future]
                group_results_map[manager.group_index] = future.result()

        group1_summary = group_results_map[1]
        group2_summary = group_results_map[2]

        if safe_emit:
            safe_emit({
                "type": "stage_update",
                "stage": "Evaluation",
                "status": "running",
                "round_number": 1,
            })

        judge_result = self.meta_evaluator.judge(question, group1_summary, group2_summary)
        evaluations = judge_result.get("evaluations", [])

        selected_group = str(judge_result.get("selected_group", "")).lower()
        if selected_group == "1":
            winner_index = 1
        elif selected_group == "2":
            winner_index = 2
        else:
            winner_index = self.leader_selector.select_leader(evaluations, round_number=1) + 1

        final_answer = judge_result["final_answer"]
        final_usage = self.llm.get_usage()

        if safe_emit:
            safe_emit({
                "type": "evaluation_completed",
                "round_number": 1,
                "evaluations": evaluations,
                "group1_answer": group1_summary["final_answer"],
                "group2_answer": group2_summary["final_answer"],
                "criteria": judge_result["criteria"],
                "reason": judge_result["reason"],
                "selected_group": judge_result["selected_group"],
                "final_answer": final_answer,
                "token_usage": final_usage,
            })
            safe_emit({
                "type": "winner_selected",
                "round_number": 1,
                "winner_index": winner_index,
                "selected_group": judge_result["selected_group"],
                "group1_answer": group1_summary["final_answer"],
                "group2_answer": group2_summary["final_answer"],
                "leader_synthesis": judge_result["reason"],
                "leader_answer": final_answer,
                "final_answer": final_answer,
                "token_usage": final_usage,
            })
            safe_emit({
                "type": "leader_synthesis_completed",
                "round_number": 1,
                "leader_synthesis": judge_result["reason"],
                "leader_answer": final_answer,
                "final_answer": final_answer,
                "token_usage": final_usage,
            })
            safe_emit({
                "type": "final_answer",
                "leader_synthesis": judge_result["reason"],
                "leader_answer": final_answer,
                "token_usage": final_usage,
            })

        round_trace = {
            "round_number": 1,
            "groups": [
                {
                    "group_index": 1,
                    "agents": {
                        "IO_Agent": group1_summary["io_answer"],
                        "CCoT_Agent": group1_summary["ccot_answer"],
                        "DDCoT_Agent": group1_summary["ddcot_answer"],
                    },
                    "group_answer": group1_summary["group_answer"],
                },
                {
                    "group_index": 2,
                    "agents": {
                        "IO_Agent": group2_summary["io_answer"],
                        "CCoT_Agent": group2_summary["ccot_answer"],
                        "DDCoT_Agent": group2_summary["ddcot_answer"],
                    },
                    "group_answer": group2_summary["group_answer"],
                },
            ],
            "evaluations": evaluations,
            "winner_index": winner_index,
            "leader_answer": final_answer,
            "final_answer": final_answer,
        }

        return {
            "leader_answer": final_answer,
            "leader_synthesis": judge_result["reason"],
            "final_answer": final_answer,
            "mode": mode,
            "model_name": self.llm.model_name,
            "groups": groups_snapshot,
            "rounds": [round_trace],
            "total_rounds": 1,
            "token_usage": final_usage,
            "group1": group1_summary,
            "group2": group2_summary,
            "judge": judge_result,
        }

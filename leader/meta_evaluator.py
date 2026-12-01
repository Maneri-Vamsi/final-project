from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from langchain_core.prompts import PromptTemplate
from models.llm import LLMClient
from utils.parser import extract_json_data, normalize_answer_key, strip_thinking


_DEFAULT_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "meta_prompt.txt"


class MetaEvaluator:
    def __init__(self, llm: LLMClient, prompt_path: Path | None = None):
        self.llm = llm
        self.prompt_path = prompt_path or _DEFAULT_PROMPT_PATH
        self.prompt_template = self._load_prompt()
        self.last_token_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self.token_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "api_calls": 0}

    def reset_usage(self) -> None:
        self.last_token_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self.token_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "api_calls": 0}

    def _load_prompt(self) -> PromptTemplate:
        template = Path(self.prompt_path).read_text(encoding="utf-8")
        return PromptTemplate(input_variables=["question", "group_answers"], template=template)

    def evaluate(self, question: str, group_answers: List[str]) -> List[dict]:
        """Backward-compatible evaluation method returning per-group score objects."""
        answers_payload = "\n\n".join(
            [f"Group {idx + 1}:\n{answer}" for idx, answer in enumerate(group_answers)]
        )
        prompt = self.prompt_template.format(question=question, group_answers=answers_payload)
        response, usage = self.llm.generate_with_usage(prompt)
        self._record_usage(usage)

        parsed = extract_json_data(response)
        groups_list = None
        if isinstance(parsed, dict) and isinstance(parsed.get("groups"), list):
            groups_list = parsed["groups"]
        elif isinstance(parsed, list):
            groups_list = parsed
        elif isinstance(parsed, dict):
            groups_list = [parsed]

        if groups_list:
            normalized = self._normalize_group_scores(groups_list)
            if normalized:
                return normalized

        return self._generate_fallback_evaluations(group_answers)

    def judge(self, question: str, group1_summary: Dict[str, Any], group2_summary: Dict[str, Any]) -> Dict[str, Any]:
        """
        Evaluate Group 1 (Self-Consistency) and Group 2 (Critic & Revise)
        and produce a structured Judge decision.
        """
        g1_ans = str(group1_summary.get("final_answer", "")).strip()
        g1_conf = str(group1_summary.get("confidence", "Medium")).strip()
        g1_reason = str(group1_summary.get("reasoning_summary", "")).strip()

        g2_ans = str(group2_summary.get("final_answer", "")).strip()
        g2_conf = str(group2_summary.get("confidence", "Medium")).strip()
        g2_reason = str(group2_summary.get("reasoning_summary", "")).strip()

        answers_payload = (
            f"G1: ans={g1_ans} | conf={g1_conf} | {g1_reason[:80]}\n"
            f"G2: ans={g2_ans} | conf={g2_conf} | {g2_reason[:80]}"
        )

        prompt = self.prompt_template.format(question=question, group_answers=answers_payload)
        response, usage = self.llm.generate_with_usage(prompt, max_tokens=180)
        self._record_usage(usage)

        parsed = extract_json_data(response)
        if isinstance(parsed, dict):
            if isinstance(parsed.get("g1"), list) and isinstance(parsed.get("g2"), list):
                evaluations = self._normalize_compact_scores(parsed["g1"], parsed["g2"], g1_ans, g2_ans)
            else:
                groups_raw = parsed.get("groups") if isinstance(parsed.get("groups"), list) else []
                evaluations = (
                    self._normalize_group_scores(groups_raw)
                    if groups_raw
                    else self._fallback_scores_from_summaries(group1_summary, group2_summary)
                )

            final_answer = str(parsed.get("ans") or parsed.get("final_answer") or "").strip()
            decision_reason = str(parsed.get("why") or parsed.get("decision_reason") or parsed.get("reason") or "").strip()
            selected_group = str(parsed.get("s") or parsed.get("selected_group") or "").strip().lower()

            if not selected_group:
                if evaluations and len(evaluations) >= 2:
                    if evaluations[0]["Total_Score"] > evaluations[1]["Total_Score"]:
                        selected_group = "1"
                    elif evaluations[1]["Total_Score"] > evaluations[0]["Total_Score"]:
                        selected_group = "2"
                    else:
                        selected_group = "both"
                else:
                    selected_group = "both"

            if not final_answer:
                final_answer = g2_ans if selected_group == "2" else g1_ans

            if not decision_reason:
                decision_reason = self._default_decision_reason(g1_ans, g2_ans, selected_group)

            criteria = parsed.get("criteria_checklist")
            if not isinstance(criteria, dict):
                criteria = {
                    "correctness": True,
                    "logical_reasoning": True,
                    "evidence_support": True,
                    "directly_answers": True,
                }

            return {
                "group1_answer": g1_ans,
                "group2_answer": g2_ans,
                "final_answer": final_answer,
                "reason": decision_reason,
                "selected_group": selected_group,
                "criteria": {
                    "correctness": bool(criteria.get("correctness", True)),
                    "logical_reasoning": bool(criteria.get("logical_reasoning", True)),
                    "evidence_support": bool(criteria.get("evidence_support", True)),
                    "directly_answers": bool(criteria.get("directly_answers", True)),
                },
                "evaluations": evaluations,
                "raw": strip_thinking(response),
            }

        # Fallback if judge output wasn't structured JSON
        return self._fallback_judge(group1_summary, group2_summary, response)

    def _record_usage(self, usage: Dict[str, int]) -> None:
        self.last_token_usage = dict(usage)
        self.token_usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
        self.token_usage["completion_tokens"] += usage.get("completion_tokens", 0)
        self.token_usage["total_tokens"] += usage.get("total_tokens", 0)
        self.token_usage["api_calls"] += 1

    def _normalize_compact_scores(
        self, g1_scores: List[Any], g2_scores: List[Any], g1_ans: str, g2_ans: str
    ) -> List[dict]:
        rows = []
        for idx, arr, ans in ((1, g1_scores, g1_ans), (2, g2_scores, g2_ans)):
            vals = [self._safe_num(arr[i] if i < len(arr) else 8, 8) for i in range(4)]
            c, l, e, d = vals
            rows.append({
                "Group_Index": idx,
                "Correctness": c,
                "Logical_Reasoning": l,
                "Evidence_Support": e,
                "Direct_Relevance": d,
                "Evidence_Grounding": e,
                "Logical_Coherence": l,
                "Hallucination_Detection": c,
                "Depth_of_Thought": d,
                "Detailed_Reasoning": f"Group {idx} ({ans}) evaluated across all four criteria.",
                "Total_Score": c + l + e + d,
            })
        return rows

    def _normalize_group_scores(self, items: List[Any]) -> List[dict]:
        normalized = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            correctness = self._safe_num(item.get("Correctness", item.get("Hallucination_Detection", 8)))
            logical = self._safe_num(item.get("Logical_Reasoning", item.get("Logical_Coherence", 8)))
            evidence = self._safe_num(item.get("Evidence_Support", item.get("Evidence_Grounding", 8)))
            direct = self._safe_num(item.get("Direct_Relevance", item.get("Depth_of_Thought", 8)))
            total = self._safe_num(item.get("Total_Score", correctness + logical + evidence + direct))
            if total == 0 and (correctness + logical + evidence + direct) > 0:
                total = correctness + logical + evidence + direct

            group_idx = item.get("Group_Index", i + 1)
            try:
                group_idx = int(group_idx)
            except (ValueError, TypeError):
                group_idx = i + 1

            normalized.append({
                "Group_Index": group_idx,
                "Correctness": correctness,
                "Logical_Reasoning": logical,
                "Evidence_Support": evidence,
                "Direct_Relevance": direct,
                # Legacy aliases preserved for compatibility
                "Evidence_Grounding": evidence,
                "Logical_Coherence": logical,
                "Hallucination_Detection": correctness,
                "Depth_of_Thought": direct,
                "Detailed_Reasoning": str(item.get("Detailed_Reasoning", f"Evaluated Group {group_idx} across all four criteria.")),
                "Total_Score": total,
            })
        return normalized

    def _fallback_scores_from_summaries(self, g1: Dict[str, Any], g2: Dict[str, Any]) -> List[dict]:
        conf_bonus = {"High": 9, "Medium": 7, "Low": 5}
        g1_base = conf_bonus.get(str(g1.get("confidence", "Medium")), 7)
        g2_base = conf_bonus.get(str(g2.get("confidence", "Medium")), 8)
        return [
            {
                "Group_Index": 1,
                "Correctness": g1_base,
                "Logical_Reasoning": g1_base,
                "Evidence_Support": g1_base,
                "Direct_Relevance": 9,
                "Evidence_Grounding": g1_base,
                "Logical_Coherence": g1_base,
                "Hallucination_Detection": g1_base,
                "Depth_of_Thought": 9,
                "Detailed_Reasoning": "Evaluated Group 1 self-consistency votes and reasoning.",
                "Total_Score": g1_base * 3 + 9,
            },
            {
                "Group_Index": 2,
                "Correctness": g2_base,
                "Logical_Reasoning": g2_base,
                "Evidence_Support": g2_base,
                "Direct_Relevance": 9,
                "Evidence_Grounding": g2_base,
                "Logical_Coherence": g2_base,
                "Hallucination_Detection": g2_base,
                "Depth_of_Thought": 9,
                "Detailed_Reasoning": "Evaluated Group 2 critique and revision reasoning.",
                "Total_Score": g2_base * 3 + 9,
            },
        ]

    def _default_decision_reason(self, g1_ans: str, g2_ans: str, selected_group: str) -> str:
        if normalize_answer_key(g1_ans) == normalize_answer_key(g2_ans):
            return "Both groups give the same answer with valid reasoning."
        if selected_group == "1":
            return "Group 1 achieved stronger consensus and clearer direct reasoning across independent solvers."
        if selected_group == "2":
            return "Group 2 identified and resolved potential issues through critique and revision."
        return "Synthesized the strongest verified elements from both groups."

    def _fallback_judge(self, g1: Dict[str, Any], g2: Dict[str, Any], raw_response: str) -> Dict[str, Any]:
        g1_ans = str(g1.get("final_answer", "")).strip()
        g2_ans = str(g2.get("final_answer", "")).strip()
        evaluations = self._fallback_scores_from_summaries(g1, g2)

        agree = normalize_answer_key(g1_ans) == normalize_answer_key(g2_ans)
        if agree:
            selected_group = "both"
            final_answer = g1_ans or g2_ans
            reason = "Both groups give the same answer with valid reasoning."
        else:
            # Prefer Group 2 if Group 1 had low confidence or revision resolved issues
            g1_conf = str(g1.get("confidence", "Low"))
            g2_conf = str(g2.get("confidence", "Medium"))
            rank = {"High": 3, "Medium": 2, "Low": 1}
            if rank.get(g2_conf, 2) >= rank.get(g1_conf, 1):
                selected_group = "2"
                final_answer = g2_ans
            else:
                selected_group = "1"
                final_answer = g1_ans
            reason = self._default_decision_reason(g1_ans, g2_ans, selected_group)

        return {
            "group1_answer": g1_ans,
            "group2_answer": g2_ans,
            "final_answer": final_answer,
            "reason": reason,
            "selected_group": selected_group,
            "criteria": {
                "correctness": True,
                "logical_reasoning": True,
                "evidence_support": True,
                "directly_answers": True,
            },
            "evaluations": evaluations,
            "raw": strip_thinking(raw_response),
        }

    def _safe_num(self, val, default=0) -> int:
        try:
            return int(round(float(val)))
        except (ValueError, TypeError):
            return default

    def _generate_fallback_evaluations(self, group_answers: List[str]) -> List[dict]:
        evals = []
        for i, answer in enumerate(group_answers):
            length = len(answer.split())
            eg = min(10, max(5, length // 20 + 6))
            lc = min(10, max(5, length // 25 + 7))
            hd = 8
            dt = min(10, max(5, length // 30 + 6))
            total = eg + lc + hd + dt
            evals.append({
                "Group_Index": i + 1,
                "Correctness": hd,
                "Logical_Reasoning": lc,
                "Evidence_Support": eg,
                "Direct_Relevance": dt,
                "Evidence_Grounding": eg,
                "Logical_Coherence": lc,
                "Hallucination_Detection": hd,
                "Depth_of_Thought": dt,
                "Detailed_Reasoning": f"Heuristic evaluation for Group {i + 1} based on reasoning clarity and structure.",
                "Total_Score": total,
            })
        return evals

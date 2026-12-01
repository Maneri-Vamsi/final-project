from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Dict, List, Optional


_THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)


def strip_thinking(text: str) -> str:
    """Remove model thinking tags if present."""
    if not text:
        return ""
    return _THINK_TAG_RE.sub("", text).strip()


def extract_json_data(text: str) -> Any:
    """Attempt to extract a JSON object or array from an LLM response."""
    cleaned = strip_thinking(text)
    if not cleaned:
        return None

    # 1. Direct JSON parse
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # 2. Markdown code fence
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
    if fence_match:
        try:
            return json.loads(fence_match.group(1).strip())
        except json.JSONDecodeError:
            pass

    # 3. Balanced JSON object or array scan
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = cleaned.find(open_ch)
        while start != -1:
            depth = 0
            in_str = False
            escape = False
            for idx in range(start, len(cleaned)):
                ch = cleaned[idx]
                if escape:
                    escape = False
                    continue
                if ch == "\\" and in_str:
                    escape = True
                    continue
                if ch == '"':
                    in_str = not in_str
                    continue
                if in_str:
                    continue
                if ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
                    if depth == 0:
                        candidate = cleaned[start : idx + 1]
                        try:
                            return json.loads(candidate)
                        except json.JSONDecodeError:
                            break
            start = cleaned.find(open_ch, start + 1)

    return None


def _extract_labeled_field(text: str, labels: List[str]) -> str:
    pattern = r"(?:^|\n)\s*(?:" + "|".join(re.escape(lbl) for lbl in labels) + r")\s*:\s*(.+?)(?=\n\s*(?:Answer|Final Answer|Reason|Reasoning|Issue|Feedback|Confidence|Explanation)\s*:|\Z)"
    match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
    if match:
        return match.group(1).strip()
    return ""


def parse_solver_response(text: str) -> Dict[str, str]:
    """Parse an agent's answer and reasoning into a normalized dictionary."""
    cleaned = strip_thinking(text)
    data = extract_json_data(cleaned)
    if isinstance(data, dict):
        answer = str(
            data.get("final_answer")
            or data.get("answer")
            or data.get("Final_Answer")
            or data.get("Answer")
            or ""
        ).strip()
        reason = str(
            data.get("reason")
            or data.get("reasoning")
            or data.get("explanation")
            or data.get("Reason")
            or ""
        ).strip()
        if answer:
            return {
                "answer": answer,
                "reason": reason or "Derived via independent reasoning.",
                "raw": cleaned,
            }

    answer = _extract_labeled_field(cleaned, ["Final Answer", "Answer"])
    reason = _extract_labeled_field(cleaned, ["Reason", "Reasoning", "Explanation"])

    if not answer and cleaned:
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
        if lines:
            # Prefer last short line if formatted as step-by-step reasoning, else first line
            last_line = lines[-1]
            if len(lines) > 1 and len(last_line) <= 120:
                answer = re.sub(r"^(?:Therefore|Thus|So|Answer is|=)\s*[:,-]?\s*", "", last_line, flags=re.IGNORECASE).strip()
                reason = reason or " ".join(lines[:-1])
            else:
                answer = lines[0]
                reason = reason or " ".join(lines[1:])

    return {
        "answer": answer or "No answer provided",
        "reason": reason or cleaned or "No reasoning provided.",
        "raw": cleaned,
    }


def parse_critic_response(text: str) -> Dict[str, Any]:
    """Parse a critic agent's feedback into structured fields."""
    cleaned = strip_thinking(text)
    data = extract_json_data(cleaned)
    if isinstance(data, dict):
        issue = str(
            data.get("issue")
            or data.get("critique")
            or data.get("feedback")
            or data.get("Issue")
            or ""
        ).strip()
        suggested = str(
            data.get("suggested_answer")
            or data.get("corrected_answer")
            or data.get("answer")
            or ""
        ).strip()
        has_issue = data.get("has_issue")
        if has_issue is None:
            lowered = issue.lower()
            has_issue = not any(
                phrase in lowered
                for phrase in ("no issue", "no issues", "no errors", "looks correct", "is correct")
            )
        return {
            "has_issue": bool(has_issue),
            "issue": issue or "No issues detected.",
            "suggested_answer": suggested,
            "raw": cleaned,
        }

    issue = _extract_labeled_field(cleaned, ["Issue", "Critique", "Feedback"]) or cleaned
    suggested = _extract_labeled_field(cleaned, ["Suggested Answer", "Corrected Answer", "Answer"])
    lowered = issue.lower()
    has_issue = not any(
        phrase in lowered
        for phrase in ("no issue", "no issues", "no errors", "looks correct", "is correct")
    )
    return {
        "has_issue": has_issue,
        "issue": issue or "No issues detected.",
        "suggested_answer": suggested,
        "raw": cleaned,
    }


def normalize_answer_key(answer: str) -> str:
    """Normalize an answer string for majority-vote grouping."""
    if not answer:
        return ""
    s = str(answer).strip()
    s = re.sub(r"^(?:the answer is|answer:|final answer:)\s*", "", s, flags=re.IGNORECASE)
    s = s.strip().strip(".,;:\"'`")
    s = re.sub(r"\s+", " ", s)

    # Normalize simple numeric strings like "120.0" -> "120" or "1,200" -> "1200"
    numeric_candidate = s.replace(",", "")
    if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", numeric_candidate):
        try:
            num = float(numeric_candidate)
            if num.is_integer():
                return str(int(num))
            return str(num)
        except ValueError:
            pass

    return s.lower()


def tally_majority_votes(agent_results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Dynamically count votes across Group 1 independent agent outputs.

    Each item in `agent_results` should contain at least `answer` and optionally `status`.
    """
    valid = [
        item for item in agent_results
        if item.get("status", "completed") == "completed" and str(item.get("answer", "")).strip()
    ]
    if not valid:
        return {
            "vote_counts": [],
            "majority_answer": "Unable to determine answer",
            "confidence": "Low",
            "total_votes": 0,
            "top_votes": 0,
            "is_tie": False,
        }

    counts: Counter[str] = Counter()
    display_map: Dict[str, str] = {}
    reasons_by_key: Dict[str, List[str]] = {}

    for item in valid:
        raw_ans = str(item["answer"]).strip()
        key = normalize_answer_key(raw_ans) or raw_ans.lower()
        counts[key] += 1
        if key not in display_map:
            display_map[key] = raw_ans
        reason = str(item.get("reason", "")).strip()
        if reason:
            reasons_by_key.setdefault(key, []).append(reason)

    ranked = counts.most_common()
    top_count = ranked[0][1]
    tied_keys = [k for k, v in ranked if v == top_count]
    is_tie = len(tied_keys) > 1

    # Tie-breaker: choose the tied answer with more substantive reasoning, preserving first occurrence
    chosen_key = tied_keys[0]
    if is_tie:
        chosen_key = max(
            tied_keys,
            key=lambda k: sum(len(r) for r in reasons_by_key.get(k, [])),
        )

    total_votes = len(valid)
    if not is_tie and top_count >= 2:
        confidence = "High"
    elif not is_tie and total_votes == 1:
        confidence = "Medium"
    elif is_tie and top_count >= 2:
        confidence = "Medium"
    else:
        confidence = "Low"

    vote_counts = [
        {
            "answer": display_map[key],
            "normalized_key": key,
            "votes": count,
            "is_winner": key == chosen_key,
        }
        for key, count in ranked
    ]

    return {
        "vote_counts": vote_counts,
        "majority_answer": display_map[chosen_key],
        "confidence": confidence,
        "total_votes": total_votes,
        "top_votes": top_count,
        "is_tie": is_tie,
    }

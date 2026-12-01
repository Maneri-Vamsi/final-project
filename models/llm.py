import ast
import json
import operator
import re
import threading
import time
from typing import Optional

from config.config import GDMADSettings
from utils.parser import extract_json_data, normalize_answer_key

try:
    from openai import OpenAI, APIError, RateLimitError
except ImportError:
    OpenAI = None  # OpenAI SDK is optional when using mock mode
    APIError = Exception
    RateLimitError = Exception


_SAFE_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _safe_eval_math_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _safe_eval_math_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_OPS:
        return _SAFE_OPS[type(node.op)](_safe_eval_math_node(node.operand))
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPS:
        left = _safe_eval_math_node(node.left)
        right = _safe_eval_math_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 20:
            raise ValueError("Exponent too large")
        return _SAFE_OPS[type(node.op)](left, right)
    raise ValueError("Unsupported expression")


def _try_solve_arithmetic(question: str) -> tuple[str, str] | None:
    """Safely detect and evaluate simple arithmetic inside a question for demo mode."""
    normalized = (
        question.replace("×", "*")
        .replace("÷", "/")
        .replace("−", "-")
        .replace("–", "-")
    )
    match = re.search(r"([-+]?\d+(?:\.\d+)?(?:\s*[+\-*/^]\s*[-+]?\d+(?:\.\d+)?)+)", normalized)
    if not match:
        return None
    expr_raw = match.group(1).strip()
    expr_py = expr_raw.replace("^", "**")
    try:
        tree = ast.parse(expr_py, mode="eval")
        value = _safe_eval_math_node(tree)
    except Exception:
        return None

    display_val = str(int(value)) if value.is_integer() else str(round(value, 4))
    display_expr = expr_raw.replace("*", "×").replace("/", "÷")
    return display_expr, display_val


class LLMClient:
    def __init__(self, settings: GDMADSettings, force_mock: Optional[bool] = None):
        self.settings = settings
        self.use_mock = self.settings.use_mock_llm if force_mock is None else force_mock
        self.api_key = self.settings.api_key
        self.model_name = self.settings.model_name
        self.client = None
        self.enabled = False

        # Thread-safe token usage tracking
        self._lock = threading.Lock()
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.api_calls = 0

        if self.use_mock:
            self.enabled = True
            return

        if self.api_key and OpenAI is not None:
            self.client = OpenAI(
                api_key=self.api_key,
                base_url=self.settings.api_base if self.settings.api_base else None,
            )
            self.enabled = True
        else:
            # Automatically fall back to mock/demo mode if no API key is configured
            self.use_mock = True
            self.enabled = True

    def generate_with_usage(
        self, prompt: str, temperature: Optional[float] = None, max_tokens: Optional[int] = None
    ) -> tuple[str, dict]:
        if self.use_mock:
            return self._mock_generate_with_usage(prompt)

        effective_max_tokens = max_tokens if max_tokens is not None else min(self.settings.max_tokens, 110)
        params = {
            "model": self.model_name,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature if temperature is not None else self.settings.temperature,
            "max_tokens": effective_max_tokens,
        }
        model_lower = (self.model_name or "").lower()
        if "groq.com" in (self.settings.api_base or "").lower() and any(
            tag in model_lower for tag in ("gpt-oss", "qwen", "deepseek")
        ):
            params["extra_body"] = {"reasoning_effort": "low"}

        response = None
        max_retries = 5
        backoff = 2.0
        for attempt in range(max_retries):
            try:
                response = self.client.chat.completions.create(**params)
                break
            except RateLimitError as e:
                if attempt == max_retries - 1:
                    raise e
                time.sleep(backoff)
                backoff *= 2
            except APIError as e:
                status = getattr(e, "status_code", None)
                if status == 400 and "extra_body" in params:
                    params.pop("extra_body", None)
                    continue
                if (status is not None and 400 <= status < 500 and status != 429) or attempt == max_retries - 1:
                    raise e
                time.sleep(backoff)

        prompt_tokens = 0
        completion_tokens = 0
        total_tokens = 0
        if response.usage:
            prompt_tokens = response.usage.prompt_tokens or 0
            completion_tokens = response.usage.completion_tokens or 0
            total_tokens = response.usage.total_tokens or (prompt_tokens + completion_tokens)

        with self._lock:
            self.prompt_tokens += prompt_tokens
            self.completion_tokens += completion_tokens
            self.total_tokens += total_tokens
            self.api_calls += 1

        call_usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }

        content = (response.choices[0].message.content or "").strip()
        return content, call_usage

    def generate(self, prompt: str, temperature: Optional[float] = None, max_tokens: Optional[int] = None) -> str:
        content, _ = self.generate_with_usage(prompt, temperature, max_tokens)
        return content

    def get_usage(self) -> dict:
        """Return current token usage stats (thread-safe)."""
        with self._lock:
            return {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.total_tokens,
                "api_calls": self.api_calls,
            }

    def reset_usage(self):
        """Reset token usage counters (thread-safe)."""
        with self._lock:
            self.prompt_tokens = 0
            self.completion_tokens = 0
            self.total_tokens = 0
            self.api_calls = 0

    def _extract_section(self, prompt: str, header: str) -> str:
        match = re.search(
            rf"{re.escape(header)}\s*\n?(.*?)(?=\n(?:Context|Scene Graph Reference|Sub-step Reference|Initial Answer|Initial:|Group answers|Format:|Answer:|Issue:|Final Answer:|Reply in|Return ONLY|1-line JSON|\Z))",
            prompt,
            flags=re.DOTALL,
        )
        return match.group(1).strip() if match else ""

    def _mock_generate_with_usage(self, prompt: str) -> tuple[str, dict]:
        # Simulate brief realistic latency in demo mode so progressive UI steps are visible
        time.sleep(0.25)

        q_line = re.search(r"(?:^|\n)(?:Q|Question):\s*(.+)", prompt)
        question = q_line.group(1).strip() if q_line else "Sample question"
        arith = _try_solve_arithmetic(question)

        if "Final Evaluation Judge Agent" in prompt or "Group answers:" in prompt:
            g1_match = re.search(r"G1[\s\S]*?ans=([^|\n]+)", prompt) or re.search(r"Group 1[\s\S]*?- Final Answer:\s*(.+)", prompt)
            g2_match = re.search(r"G2[\s\S]*?ans=([^|\n]+)", prompt) or re.search(r"Group 2[\s\S]*?- Final Answer:\s*(.+)", prompt)
            g1_ans = g1_match.group(1).strip() if g1_match else "Simulated Group 1 Answer"
            g2_ans = g2_match.group(1).strip() if g2_match else "Simulated Group 2 Answer"
            agree = normalize_answer_key(g1_ans) == normalize_answer_key(g2_ans)
            chosen = g1_ans if agree else g2_ans
            selected_group = "both" if agree else "2"
            reason = (
                "Both groups give the same correct answer with valid reasoning."
                if agree
                else "Group 2 refined its response through critic feedback and revision."
            )
            mock_response = json.dumps({
                "groups": [
                    {
                        "Group_Index": 1,
                        "Correctness": 9,
                        "Logical_Reasoning": 9,
                        "Evidence_Support": 8,
                        "Direct_Relevance": 10,
                        "Detailed_Reasoning": "Majority vote resolved minor variance among independent solvers.",
                        "Total_Score": 36,
                    },
                    {
                        "Group_Index": 2,
                        "Correctness": 9,
                        "Logical_Reasoning": 9,
                        "Evidence_Support": 9,
                        "Direct_Relevance": 10,
                        "Detailed_Reasoning": "Critique and revision verified the calculation and reasoning.",
                        "Total_Score": 37,
                    },
                ],
                "criteria_checklist": {
                    "correctness": True,
                    "logical_reasoning": True,
                    "evidence_support": True,
                    "directly_answers": True,
                },
                "selected_group": selected_group,
                "final_answer": chosen,
                "decision_reason": reason,
            })

        elif "revising your initial answer" in prompt:
            c1_suggest = re.search(r"Critique 1[\s\S]*?:\s*(.+)", prompt)
            if arith:
                expr, val = arith
                mock_response = json.dumps({
                    "final_answer": val,
                    "reason": f"Corrected after feedback. {expr} = {val}.",
                    "confidence": "High",
                })
            else:
                init_match = re.search(r"(?:Your Initial Answer|Initial):\s*([^\n(]+)", prompt)
                init_ans = init_match.group(1).strip() if init_match else "Simulated revised answer"
                mock_response = json.dumps({
                    "final_answer": init_ans,
                    "reason": f"Verified and refined after critic feedback ({c1_suggest.group(1).strip()[:80] if c1_suggest else 'checked'}). [Demo Mode]",
                    "confidence": "High",
                })

        elif "independent Critic Agent" in prompt:
            init_match = re.search(r"Initial(?: Solver)? Answer:\s*(.+)", prompt)
            init_ans = init_match.group(1).strip() if init_match else ""
            is_critic_2 = "Agent 2" in prompt
            if arith:
                expr, val = arith
                wrong = normalize_answer_key(init_ans) != normalize_answer_key(val)
                if wrong:
                    issue = (
                        f"Your calculation is incorrect. {expr} is not {init_ans}."
                        if is_critic_2
                        else f"Recheck the calculation. {expr} equals {val}."
                    )
                    mock_response = json.dumps({
                        "has_issue": True,
                        "issue": issue,
                        "suggested_answer": val,
                    })
                else:
                    mock_response = json.dumps({
                        "has_issue": False,
                        "issue": f"Calculation verified: {expr} = {val}.",
                        "suggested_answer": val,
                    })
            else:
                issue = (
                    "Check key assumptions and ensure the core claim directly answers the prompt."
                    if is_critic_2
                    else "Add a concise supporting justification to strengthen clarity."
                )
                mock_response = json.dumps({
                    "has_issue": True,
                    "issue": issue,
                    "suggested_answer": init_ans,
                })

        elif "Agent 1 (IO Agent)" in prompt:
            is_group2_init = "Group 2 Initial Solver" in prompt
            if arith:
                expr, val = arith
                if is_group2_init:
                    # Simulate an initial slip for Group 2 so Critics & Revise are meaningfully demonstrated
                    try:
                        slip = str(int(float(val) - 2)) if float(val).is_integer() else str(round(float(val) - 2, 2))
                    except Exception:
                        slip = val
                    mock_response = json.dumps({
                        "answer": slip,
                        "reason": f"Initial draft estimate for {expr}.",
                    })
                else:
                    mock_response = json.dumps({
                        "answer": val,
                        "reason": f"{expr} = {val}",
                    })
            else:
                snippet = question.strip().rstrip("?")
                mock_response = json.dumps({
                    "answer": f"Simulated direct answer for: {snippet[:48]}",
                    "reason": "Simulated IO Agent direct response (Demo Mode).",
                })

        elif "Agent 2 (CCoT Agent)" in prompt:
            if arith:
                expr, val = arith
                mock_response = json.dumps({
                    "answer": val,
                    "reason": f"{expr} = {val}",
                })
            else:
                snippet = question.strip().rstrip("?")
                mock_response = json.dumps({
                    "answer": f"Simulated direct answer for: {snippet[:48]}",
                    "reason": "Simulated CCoT Agent relational reasoning (Demo Mode).",
                })

        elif "Agent 3 (DDCoT Agent)" in prompt:
            if arith:
                expr, val = arith
                try:
                    slip = str(int(float(val) - 2)) if float(val).is_integer() else str(round(float(val) - 2, 2))
                except Exception:
                    slip = val
                mock_response = json.dumps({
                    "answer": slip,
                    "reason": f"Approximate sub-step calculation for {expr} yielded {slip}.",
                })
            else:
                snippet = question.strip().rstrip("?")
                mock_response = json.dumps({
                    "answer": f"Simulated alternative framing for: {snippet[:40]}",
                    "reason": "Simulated DDCoT Agent decomposed reasoning (Demo Mode).",
                })
        else:
            mock_response = json.dumps({
                "answer": "Simulated response (Demo Mode)",
                "reason": "Generated by local Demo/Mock LLM mode.",
            })

        prompt_tokens = max(12, len(prompt.split()) * 2)
        completion_tokens = max(8, len(mock_response.split()) * 2)
        total_tokens = prompt_tokens + completion_tokens

        with self._lock:
            self.api_calls += 1
            self.prompt_tokens += prompt_tokens
            self.completion_tokens += completion_tokens
            self.total_tokens += total_tokens

        call_usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
        return mock_response, call_usage

    def _mock_generate(self, prompt: str) -> str:
        content, _ = self._mock_generate_with_usage(prompt)
        return content

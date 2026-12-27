# Agent Communication & Framework Architecture Guide

This document explains **which frameworks and libraries** power the multi-agent system, **how each agent communicates** across Group 1, Group 2, and the Judge, and **the exact code** responsible for that communication.

---

## 1. Frameworks & Stack Used

From [`requirements.txt`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/requirements.txt) and the active imports across the codebase:

| Layer | Framework / Library | Version | Role in This Project |
| :--- | :--- | :--- | :--- |
| **Web API & Streaming** | **FastAPI** + **Uvicorn** | `0.141.0` / `0.26.1` | Serves the web UI (`GET /`), JSON endpoint, and real-time NDJSON streaming (`POST /debate`) in [`main.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/main.py). |
| **Schema & Config** | **Pydantic** + `pydantic-settings` | `2.9.0` | Validates `QuestionRequest` / `DebateResponse` and loads `.env` settings in [`config/config.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/config/config.py). |
| **LLM Client SDK** | **OpenAI Python SDK** | `1.6.0` | Calls any OpenAI-compatible chat completions endpoint (configured for Groq via `API_BASE=https://api.groq.com/openai/v1`) in [`models/llm.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/models/llm.py). |
| **Prompt Templates** | **LangChain Core (`PromptTemplate`)** | `langchain==0.0.460` | Formats reusable `.txt` prompt templates for solvers, critics, reviser, and judge in `agents/`, `group/`, and `leader/`. |
| **Concurrency & Orchestration** | **Python Stdlib** (`ThreadPoolExecutor`, `threading.Lock`, `queue.Queue`) | Python `3.10` | Custom multi-agent orchestrator in [`debate/debate_engine.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/debate/debate_engine.py) and [`group/group_manager.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/group/group_manager.py) for parallel execution and thread-safe event streaming. |
| **Frontend Streaming** | **Vanilla JS (`fetch` + `ReadableStream`)** | Browser ES6+ | Consumes newline-delimited JSON (`application/x-ndjson`) events live in [`static/app.js`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/static/app.js). |

> **Note:** `langgraph==0.1.0` is listed in `requirements.txt`, while the active orchestration is implemented directly in pure Python (`DebateEngine` + `GroupManager`) using `ThreadPoolExecutor` rather than a compiled LangGraph graph.

---

## 2. End-to-End Communication Flow

```mermaid
flowchart TD
    UI["Browser UI (static/app.js)"] -->|"POST /debate (NDJSON stream)"| API["FastAPI + Queue (main.py)"]
    API -->|"Thread"| ENG["DebateEngine (debate/debate_engine.py)"]

    ENG -->|"Parallel ThreadPoolExecutor(2)"| G1["Group 1 Manager (Self-Consistency)"]
    ENG -->|"Parallel ThreadPoolExecutor(2)"| G2["Group 2 Manager (Critic & Revise)"]

    subgraph Group 1: No Inter-Agent Communication
        G1 -->|"Isolated Q"| A1["IO_Agent"]
        G1 -->|"Isolated Q"| A2["CCoT_Agent"]
        G1 -->|"Isolated Q"| A3["DDCoT_Agent"]
        A1 -->|"Answer + Reason"| MV["tally_majority_votes()"]
        A2 -->|"Answer + Reason"| MV
        A3 -->|"Answer + Reason"| MV
    end

    subgraph Group 2: Sequential Inter-Agent Communication
        G2 -->|"1. Q"| S1["IO_Agent (Initial Solver)"]
        S1 -->|"Initial Answer + Reason"| C1["CCoT_Agent (Critic 1)"]
        S1 -->|"Initial Answer + Reason"| C2["DDCoT_Agent (Critic 2)"]
        C1 -->|"Issue + Suggestion"| R1["IO_Agent (Revises)"]
        C2 -->|"Issue + Suggestion"| R1
    end

    MV -->|"group1_summary"| JUDGE["MetaEvaluator.judge() (Judge Agent)"]
    R1 -->|"group2_summary"| JUDGE
    JUDGE -->|"Final Answer + Reason"| API
    API -->|"NDJSON Stream Events"| UI
```

---

## 3. How Each Group & Agent Communicates

### A. Agent-to-LLM Communication (`LLMClient` + Agent Wrappers)

Every agent (`IOAgent`, `CCoTAgent`, `DDCoTAgent`) communicates with the external LLM through a shared thread-safe [`LLMClient`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/models/llm.py#L73-L160) instance.

- **Code:** [`agents/io_agent.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/agents/io_agent.py#L29-L44), [`agents/ccot_agent.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/agents/ccot_agent.py#L28-L45), [`agents/ddcot_agent.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/agents/ddcot_agent.py#L28-L44)
- **How it works:**
  1. Each agent loads its prompt template via LangChain's `PromptTemplate`.
  2. `run(...)` formats the prompt variables and calls `self.run_raw_prompt(prompt)`.
  3. `run_raw_prompt(prompt)` calls `self.llm.generate_with_usage(prompt)`, which sends an OpenAI-compatible `chat.completions.create(...)` request (or runs `_mock_generate_with_usage` in mock mode) and updates per-agent and global token counters under a `threading.Lock()`.

```python
# agents/io_agent.py (lines 29-36)
def run_raw_prompt(self, prompt: str) -> str:
    content, usage = self.llm.generate_with_usage(prompt)
    self.last_token_usage = usage
    self.token_usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
    self.token_usage["completion_tokens"] += usage.get("completion_tokens", 0)
    self.token_usage["total_tokens"] += usage.get("total_tokens", 0)
    self.token_usage["api_calls"] += 1
    return content
```

---

### B. Group 1 Communication: Isolated Solving + Majority Voting

In Group 1, **agents do not communicate with each other**. Each agent receives only the user's question and solves independently in parallel.

- **Code:** [`GroupManager._run_group1_self_consistency`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/group/group_manager.py#L81-L217) and [`tally_majority_votes`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/utils/parser.py#L198-L274)
- **Communication pattern:**
  1. `GroupManager` defines 3 isolated runners (`IO_Agent`, `CCoT_Agent`, `DDCoT_Agent`), passing `"Independent solving mode."` / `"{}"` / `"None"` with **no peer answers**.
  2. All 3 run concurrently inside `ThreadPoolExecutor(max_workers=3)`.
  3. Each raw LLM reply is parsed into `{"answer", "reason"}` by `parse_solver_response(...)` and stored in `self.context` ([`GroupContext`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/memory/context.py#L5-L23)) **after** completion.
  4. `tally_majority_votes(ordered_agents)` normalizes answers (e.g., `"120.0"` → `"120"`), counts votes, breaks ties by reasoning length, and computes `confidence` (`High`, `Medium`, or `Low`).

```python
# group/group_manager.py (lines 88-92 & 155-164)
agent_specs = [
    ("io", "IO_Agent", "Agent 1 (IO Agent)", self.io_agent, lambda: self.io_agent.run(question, round_number, "Independent solving mode.")),
    ("ccot", "CCoT_Agent", "Agent 2 (CCoT Agent)", self.ccot_agent, lambda: self.ccot_agent.run(question, round_number, "Independent solving mode.", "{}")),
    ("ddcot", "DDCoT_Agent", "Agent 3 (DDCoT Agent)", self.ddcot_agent, lambda: self.ddcot_agent.run(question, round_number, "Independent solving mode.", "None")),
]
...
with ThreadPoolExecutor(max_workers=3) as executor:
    futures = [executor.submit(run_single, spec) for spec in agent_specs]
    for fut in as_completed(futures):
        key, res = fut.result()
        agent_results_map[key] = res

ordered_agents = [agent_results_map[k] for k in ("io", "ccot", "ddcot")]
voting = tally_majority_votes(ordered_agents)
```

---

### C. Group 2 Communication: Sequential Critique & Revise (`Generate → Critique → Revise`)

In Group 2, **agents explicitly pass messages sequentially** from Solver → Critics → Reviser.

- **Code:** [`GroupManager._run_group2_critic_revise`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/group/group_manager.py#L219-L501)
- **Templates:** [`prompts/critic_prompt.txt`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/prompts/critic_prompt.txt) and [`prompts/revise_prompt.txt`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/prompts/revise_prompt.txt)
- **3-Step Communication:**
  1. **Step 1 (Solver → Shared `initial_obj`):** `self.io_agent.run(...)` produces the initial answer and reasoning (`initial_obj = {"answer": ..., "reason": ...}`).
  2. **Step 2 (Solver Output → 2 Parallel Critics):** `CCoT_Agent` (`Agent 2 (Critic)`) and `DDCoT_Agent` (`Agent 3 (Critic)`) run in parallel via `ThreadPoolExecutor(max_workers=2)`. Both receive `question`, `initial_obj["answer"]`, and `initial_obj["reason"]` formatted into `_critic_template`. Each returns `{"has_issue", "issue", "suggested_answer"}` parsed by `parse_critic_response(...)`.
  3. **Step 3 (Critics → Original Solver Revises):**
     - If both critics confirm `has_issue == False`, Group 2 saves tokens by confirming `initial_obj["answer"]` directly without an extra LLM call.
     - Otherwise, `self.io_agent.run_raw_prompt(revise_prompt)` sends the initial answer plus both critics' `issue` and `suggested_answer` back to `Agent 1`, which outputs the revised `final_answer`, `reason`, and `confidence`.

```python
# group/group_manager.py (lines 300-307 & 385-396)
# Step 2: Critics receive Initial Solver's answer & reason
prompt = self._critic_template.format(
    critic_role=critic_name,
    question=question,
    initial_answer=initial_obj["answer"],
    initial_reason=initial_obj["reason"],
)
raw_critic = agent_obj.run_raw_prompt(prompt)
parsed_critic = parse_critic_response(raw_critic)

# Step 3: Agent 1 receives both Critics' feedback to revise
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
```

---

### D. Cross-Group Coordination & Final Judge Communication

[`DebateEngine`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/debate/debate_engine.py#L13-L208) coordinates both groups concurrently and passes their condensed results to the Judge Agent ([`MetaEvaluator.judge`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/leader/meta_evaluator.py#L55-L136)).

- **Parallel Group Execution:** `ThreadPoolExecutor(max_workers=2)` runs `group_managers[0]` (Group 1) and `group_managers[1]` (Group 2) simultaneously.
- **Thread-Safe Event Bus:** `DebateEngine._thread_safe_emit` wraps the callback `emit(event)` with `self._emit_lock` (`threading.Lock()`) so parallel groups/agents never interleave or corrupt streamed events.
- **Judge Communication:** Once both futures finish, `self.meta_evaluator.judge(question, group1_summary, group2_summary)` sends only concise summaries (answer, confidence, and up to 80 characters of reasoning) to [`prompts/meta_prompt.txt`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/prompts/meta_prompt.txt) to save tokens, then parses the Judge's comparison scores, `final_answer`, and `reason`.

```python
# debate/debate_engine.py (lines 92-113)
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
...
judge_result = self.meta_evaluator.judge(question, group1_summary, group2_summary)
```

---

## 4. Backend-to-Frontend Real-Time Streaming (`Queue` + NDJSON)

To show each agent's state (`Running`, `Completed`, tokens, votes, critiques, judge decision) live in the UI while agents run in background threads:

1. **Server Producer-Consumer Queue ([`main.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/main.py#L86-L127)):**
   - `/debate` creates a `queue.Queue()` when `Accept: application/x-ndjson` is present.
   - A background `threading.Thread` runs `active_pipeline.run_with_trace(question, emit)`, pushing each event dictionary (`agent_started`, `agent_completed`, `group_round_completed`, `evaluation_completed`, `winner_selected`, `final_answer`, `complete`) onto `event_queue`.
   - `StreamingResponse(event_stream(), media_type="application/x-ndjson")` reads from `event_queue` and flushes each JSON line to the browser immediately.
2. **Browser Consumer ([`static/app.js`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/static/app.js#L697-L723)):**
   - `streamDebate(question)` uses `fetch("/debate", ...)` and `res.body.getReader()` + `TextDecoder` to parse each incoming NDJSON line and pass it to `handleEvent(event)`.

---

## 5. Summary of Communication Files

| File | Responsibility |
| :--- | :--- |
| [`main.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/main.py) | FastAPI endpoints, `Thread` + `Queue` bridge, NDJSON streaming |
| [`workflow/pipeline.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/workflow/pipeline.py) | Instantiates `LLMClient` and `DebateEngine` from `GDMADSettings` |
| [`debate/debate_engine.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/debate/debate_engine.py) | Runs Group 1 & Group 2 in parallel, locks `emit()`, invokes Judge |
| [`group/group_manager.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/group/group_manager.py) | Implements Group 1 (isolated parallel + vote) & Group 2 (Solver → Critics → Revise) |
| [`memory/context.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/memory/context.py) | Stores per-group trace entries (`GroupContext`) |
| [`agents/io_agent.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/agents/io_agent.py), [`ccot_agent.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/agents/ccot_agent.py), [`ddcot_agent.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/agents/ddcot_agent.py) | Individual agent wrappers with LangChain `PromptTemplate` + token tracking |
| [`leader/meta_evaluator.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/leader/meta_evaluator.py) | Judge Agent comparing Group 1 and Group 2 outputs |
| [`models/llm.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/models/llm.py) | OpenAI SDK / Groq transport, retries, reasoning effort, mock fallback |
| [`utils/parser.py`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/utils/parser.py) | Parses answers/critiques and computes `tally_majority_votes` |
| [`static/app.js`](file:///c:/Users/vamsi/OneDrive/Documents/final%20year%20project/static/app.js) | Consumes NDJSON stream and updates Group 1, Group 2, Judge, and Final Output UI |

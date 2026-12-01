from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from config.config import GDMADSettings
from debate.debate_engine import DebateEngine
from models.llm import LLMClient


class DebatePipeline:
    def __init__(self, settings: GDMADSettings, force_mock: Optional[bool] = None):
        self.settings = settings
        self.llm = LLMClient(settings, force_mock=force_mock)
        self.engine = DebateEngine(self.llm, groups=self.settings.groups, rounds=self.settings.rounds)

    def run(self, question: str) -> str:
        return self.engine.run(question)

    def run_with_trace(self, question: str, emit: Callable[[dict], None] | None = None) -> Dict[str, Any]:
        return self.engine.run_with_trace(question, emit)

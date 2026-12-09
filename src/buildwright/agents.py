from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.models import Model

from .config import ROLES, Settings
from .registry import ModelRegistry


class Plan(BaseModel):
    """Structured output of the planner agent."""

    steps: list[str] = Field(min_length=1, max_length=5)
    needs_strong_model: bool = Field(
        default=False,
        description="true only when the task needs the strong remote model",
    )


class Review(BaseModel):
    """Structured output of the reviewer agent."""

    verdict: Literal["pass", "fail"]
    comments: str


class SlicedFeature(BaseModel):
    """One proposed vertical slice of a concept."""

    name: str = Field(pattern=r"^[a-z0-9_]+$")
    title: str
    description: str
    acceptance: list[str] = Field(min_length=2, max_length=5)


class SliceProposal(BaseModel):
    """Structured output of the slicer agent: the proposed feature list."""

    features: list[SlicedFeature] = Field(min_length=2, max_length=8)


ModelFactory = Callable[[str], Model]  # role -> Model (tests use TestModel)


@dataclass
class Wright:
    """Agent factory: each role wired to the model assigned to it in Settings."""

    settings: Settings
    registry: ModelRegistry | None = None
    model_factory: ModelFactory | None = None

    def model_for(self, role: str) -> Model:
        if role not in ROLES:
            raise KeyError(f"unknown role '{role}'. Known: {', '.join(ROLES)}")
        if self.model_factory is not None:
            return self.model_factory(role)
        assert self.registry is not None, "registry required without model_factory"
        return self.registry.build(self.settings.role_model(role))

    def planner(self) -> Agent[None, Plan]:
        return Agent(
            self.model_for("planner"),
            output_type=Plan,
            instructions=(
                "You are a task planner. Break the user task into 1-5 concrete steps. "
                "Set needs_strong_model=true only for hard reasoning or code-heavy tasks."
            ),
        )

    def slicer(self) -> Agent[None, SliceProposal]:
        return Agent(
            self.model_for("planner"),
            output_type=SliceProposal,
            instructions=(
                "You slice a product concept into vertical, user-facing "
                "features. Walking skeleton first. Each slice is demoable on "
                "its own and sized so an implementer finishes it in a few "
                "batches. 2-6 slices total. Names are snake_case slugs unique "
                "on the board. Acceptance lists 2-4 concrete, checkable "
                "criteria. Never repeat what the board already marks done."
            ),
        )

    def worker(self) -> Agent[None, str]:
        return Agent(
            self.model_for("worker"),
            instructions="You are a meticulous engineer. Execute the given step. Be concise.",
        )

    def reviewer(self) -> Agent[None, Review]:
        return Agent(
            self.model_for("reviewer"),
            output_type=Review,
            retries=3,  # models locals (p.ex. Strata) fallen el format JSON al primer intent
            instructions=(
                "You are a strict reviewer. Judge the work against the task; "
                "reply verdict pass or fail with short comments."
            ),
        )

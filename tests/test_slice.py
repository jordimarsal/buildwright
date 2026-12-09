"""`buildwright harness slice`: concept -> proposed feature list (planner role).

The dispatch parameter stands in for the LLM in tests: it receives the prompt
and returns the structured proposal JSON — zero network, zero model load.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from buildwright.agents import Wright
from buildwright.cli import cmd_harness_slice
from buildwright.config import Settings


def _sliced(**kwargs: object) -> dict[str, object]:
    return kwargs


PROPOSAL_JSON = json.dumps(
    {
        "features": [
            _sliced(
                name="walkthrough",
                title="Walking skeleton",
                description="The smallest playable loop, end to end.",
                acceptance=["the game boots", "one resource is collectable"],
            ),
            _sliced(
                name="rooms_ui",
                title="Rooms UI",
                description="One scene per room with the house layout.",
                acceptance=["rooms render", "navigation works"],
            ),
        ]
    }
)


def _make_slice_project(tmp_path: Path, status: str) -> Path:
    root = tmp_path / "proj"
    (root / "harness").mkdir(parents=True)
    (root / "concept.md").write_text(
        "# alquimicat\n\nUn incremental d'alquímia en pixel-art.", encoding="utf-8"
    )
    features = [
        {
            "id": 1,
            "name": "walkthrough",
            "title": "t",
            "description": "d",
            "acceptance": ["a"],
            "status": status,
        }
    ]
    (root / "harness" / "feature_list.json").write_text(
        json.dumps(
            {
                "project": {
                    "name": "proj",
                    "parallel": False,
                    "modules": [],
                    "audit_level": "basic",
                },
                "features": features,
            }
        ),
        encoding="utf-8",
    )
    return root


def test_slice_refuses_while_features_are_in_flight(tmp_path: Path) -> None:
    root = _make_slice_project(tmp_path, "in_progress")
    with pytest.raises(RuntimeError, match="in flight"):
        cmd_harness_slice(Settings(models_file="/dev/null"), str(root), apply=False)


def test_slice_writes_the_proposal_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _make_slice_project(tmp_path, "done")

    cmd_harness_slice(
        Settings(models_file="/dev/null"),
        str(root),
        apply=False,
        dispatch=lambda prompt: PROPOSAL_JSON,
    )

    proposal_path = root / ".farga" / "feature-proposal.json"
    data = json.loads(proposal_path.read_text(encoding="utf-8"))
    assert [f["name"] for f in data["features"]] == ["walkthrough", "rooms_ui"]
    out = capsys.readouterr().out
    assert "slice proposal written" in out
    assert "rooms_ui" in out


def test_slice_apply_merges_with_next_ids_and_dedupes_names(tmp_path: Path) -> None:
    """The existing done `walkthrough` stays untouched; the proposed dupe is
    renamed and appended with the next ids, statuses pending."""
    root = _make_slice_project(tmp_path, "done")

    cmd_harness_slice(
        Settings(models_file="/dev/null"),
        str(root),
        apply=True,
        dispatch=lambda prompt: PROPOSAL_JSON,
    )

    board = json.loads((root / "harness" / "feature_list.json").read_text(encoding="utf-8"))
    names = [f["name"] for f in board["features"]]
    assert names == ["walkthrough", "walkthrough_2", "rooms_ui"]
    statuses = [f["status"] for f in board["features"]]
    assert statuses == ["done", "pending", "pending"]
    ids = [f["id"] for f in board["features"]]
    assert ids == [1, 2, 3]


def test_slicer_agent_is_wired_to_the_planner_role() -> None:
    used: list[str] = []

    def factory(role: str) -> object:
        used.append(role)
        raise RuntimeError("no model needed for the wiring check")

    wright = Wright(settings=Settings(models_file="/dev/null"), model_factory=factory)
    with pytest.raises(RuntimeError):
        wright.slicer()

    assert used == ["planner"]


def test_slice_prompt_includes_the_existing_project_files(tmp_path: Path) -> None:
    """The slicer must see what is already implemented, or it re-proposes
    built work (a board only says 'done', not what the files are)."""
    root = _make_slice_project(tmp_path, "done")
    (root / "core" / "economy.gd").parent.mkdir(parents=True, exist_ok=True)
    (root / "core" / "economy.gd").write_text("# existing core", encoding="utf-8")
    import subprocess

    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "add", "-A"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=root, capture_output=True, check=True)

    captured_prompts: list[str] = []

    cmd_harness_slice(
        Settings(models_file="/dev/null"),
        str(root),
        apply=False,
        dispatch=lambda prompt: captured_prompts.append(prompt) or PROPOSAL_JSON,
    )

    assert captured_prompts, "the slicer never received a prompt"
    assert "EXISTING PROJECT FILES" in captured_prompts[0]
    assert "core/economy.gd" in captured_prompts[0]

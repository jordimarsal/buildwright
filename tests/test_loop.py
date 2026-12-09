"""Phase 2 tests: the full feature loop — batches, hard gates, human gates.

Everything runs offline: the implementer and the reviewer are injected fakes
(`make_context(..., dispatch=..., review=...)`), git is a local fixture repo.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from langgraph.types import Command, RunnableConfig
from pydantic import ValidationError

from buildwright.cli import cmd_harness_gate, cmd_harness_run
from buildwright.config import Settings
from buildwright.harness import HarnessProject
from buildwright.loop import (
    GauntletVerdict,
    LoopContext,
    ReviewVerdict,
    build_loop_graph,
    initial_seed,
    loop_session,
    make_context,
    pending_interrupt,
    prepare_seed,
    retro_line,
    run_audit_gate,
    run_init_gate,
    run_trace_gate,
    set_feature_status,
    worktree_fingerprint,
)

APPROVED = ReviewVerdict(verdict="APPROVED", summary="looks good", traceability=["R1"])
CHANGES = ReviewVerdict(
    verdict="CHANGES_REQUESTED", summary="not yet", required_changes=["cover R2"]
)


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    )


def make_repo(
    tmp_path: Path,
    *,
    audit_level: str = "basic",
    tasks: tuple[str, ...] = ("T1", "one", "T2", "two", "T3", "three"),
    init_sh: str = "#!/bin/bash\necho 'tests green'\necho '[OK]'\n",
    queue: bool = False,
    parallel: bool = False,
    gauntlet_sh: str | None = None,
) -> Path:
    """A harness-initialized git project with one in_progress feature.

    `queue=True` adds a second, `pending` feature (f0_new) with no spec —
    the phase-3 queue picks it after f2_hub finalizes. `parallel=True` sets
    the project flag (features start together). `gauntlet_sh` writes the
    module's mechanical gate script.
    """
    root = tmp_path / "proj"
    spec = root / "harness" / "specs" / "f2_hub"
    spec.mkdir(parents=True)
    features: list[dict] = [
        {
            "id": 1,
            "name": "f2_hub",
            "title": "Hub endpoint",
            "description": "one hub",
            "acceptance": ["A1: it hubs"],
            "status": "in_progress",
        }
    ]
    if queue:
        features.insert(
            0,
            {
                "id": 0,
                "name": "f0_new",
                "title": "Future thing",
                "description": "not started",
                "acceptance": ["A0: it works"],
                "status": "pending",
            },
        )
    (root / "harness" / "feature_list.json").write_text(
        json.dumps(
            {
                "project": {
                    "name": "demo",
                    "parallel": parallel,
                    "modules": ["api"],
                    "audit_level": audit_level,
                },
                "features": features,
            }
        ),
        encoding="utf-8",
    )
    (spec / "requirements.md").write_text("R1: the hub exists\n", encoding="utf-8")
    (spec / "design.md").write_text("# Design\n", encoding="utf-8")
    rows = "\n".join(f"- [ ] {tasks[i]}: {tasks[i + 1]}" for i in range(0, len(tasks), 2))
    (spec / "tasks.md").write_text(f"# Tasks\n\n{rows}\n", encoding="utf-8")
    tests = root / "tests"
    tests.mkdir(parents=True, exist_ok=True)
    (tests / "test_hub.py").write_text(
        "def test_hub_exists():\n    assert True\n", encoding="utf-8"
    )
    (root / "harness" / "init.sh").write_text(init_sh, encoding="utf-8")
    if gauntlet_sh is not None:
        tools = root / "harness" / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        (tools / "gauntlet.sh").write_text(gauntlet_sh, encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "architecture.md").write_text("# Arch\n", encoding="utf-8")
    git(root, "init", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-m", "init: harness scaffold")
    return root


class FakeDispatch:
    """Offline implementer: parses `Your batch: T<n>`, marks boxes, writes files."""

    def __init__(self, root: Path, feature: str = "f2_hub", *, writes: bool = True):
        self.worktree = root / ".buildwright" / "worktrees" / feature
        self.feature = feature
        self.writes = writes
        self.calls = 0
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        self.calls += 1
        m = re.search(r"Your batch: ([^\n]+)", prompt)
        batch = m.group(1).split(", ") if m else []
        if not self.writes:
            return "done (nothing written)"
        # append the impl log — every dispatch must change the worktree
        log = self.worktree / "harness" / "progress" / f"impl_{self.feature}.md"
        log.parent.mkdir(parents=True, exist_ok=True)
        table_needed = not log.exists() or "## Traceability" not in log.read_text(
            encoding="utf-8"
        )
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"\n## dispatch {self.calls}\ndid: {', '.join(batch)}\n")
            if table_needed:
                # the protocol's impl table (v1.1): files must carry their
                # `feature:` attribute or the checker ignores them
                fh.write(f"\nfeature: {self.feature}\n")
                fh.write(
                    "\n## Traceability\n"
                    "| Requirement | Test(s) | Implementation file(s) | Status |\n"
                    "|-------------|---------|------------------------|--------|\n"
                    f"| R1 | test_hub_exists | src/impl_{batch[0] if batch else 'T1'}.py | done |\n"
                )
        for tid in batch:
            src = self.worktree / "src" / f"impl_{tid}.py"
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text(f"# impl for {tid}\nVALUE = {tid!r}\n", encoding="utf-8")
        tasks = self.worktree / "harness" / "specs" / self.feature / "tasks.md"
        text = tasks.read_text(encoding="utf-8")
        for tid in batch:
            text = re.sub(rf"- \[ \] {re.escape(tid)}:", f"- [x] {tid}:", text)
        tasks.write_text(text, encoding="utf-8")
        return f"done {', '.join(batch)} -> src/impl_{batch[0]}.py" if batch else "done"


class ScriptedReview:
    """Reviewer with a scripted verdict list (last one repeats)."""

    def __init__(self, *verdicts: ReviewVerdict):
        self.verdicts = list(verdicts)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> ReviewVerdict:
        self.prompts.append(prompt)
        return self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]


class ScriptedSpec:
    """Offline spec-author: writes the trio into the worktree (or skips).

    Resolves the feature worktree from the project root at call time — by then
    `make_context` has created it.
    """

    def __init__(self, root: Path, feature: str = "f0_new", *, writes: bool = True):
        self.worktree = root / ".buildwright" / "worktrees" / feature
        self.writes = writes
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.writes:
            return "thought about it (nothing written)"
        base = self.worktree / "harness" / "specs" / "f0_new"
        base.mkdir(parents=True, exist_ok=True)
        (base / "requirements.md").write_text(
            "R1: it works\n\n| R1 | | | pending |\n", encoding="utf-8"
        )
        (base / "design.md").write_text("# Design\n", encoding="utf-8")
        (base / "tasks.md").write_text("- [ ] T1: do it (refs R1)\n", encoding="utf-8")
        return "DONE — spec trio written"


class ScriptedGauntlet:
    """Gauntlet reviewer with a scripted verdict list (last one repeats)."""

    def __init__(self, *verdicts: GauntletVerdict):
        self.verdicts = list(verdicts)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> GauntletVerdict:
        self.prompts.append(prompt)
        return self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]


def ctx_for(
    root: Path,
    dispatch: Callable[[str], str],
    review: Callable[[str], ReviewVerdict],
    *,
    max_tasks: int = 3,
    max_batches: int = 10,
    max_cost_usd: float = 0.0,
    spec: Callable[[str], str] | None = None,
    gauntlet: Callable[[str], GauntletVerdict] | None = None,
    feature: str = "f2_hub",
) -> LoopContext:
    project = HarnessProject.load(root)
    return make_context(
        project,
        feature,
        max_tasks=max_tasks,
        max_batches=max_batches,
        max_cost_usd=max_cost_usd,
        dispatch=dispatch,
        review=review,
        spec=spec,
        gauntlet=gauntlet,
    )


CFG: RunnableConfig = {"configurable": {"thread_id": "f2_hub"}}


def cfg_for(feature: str) -> RunnableConfig:
    return {"configurable": {"thread_id": feature}}


def invoke(ctx: LoopContext, seed: object, cfg: RunnableConfig = CFG):
    with loop_session(ctx.project.root) as saver:
        graph = build_loop_graph(ctx, saver)
        return graph.invoke(seed, cfg)  # type: ignore[arg-type]


def resume(
    ctx: LoopContext, decision: str, comments: str = "", cfg: RunnableConfig = CFG
) -> object:
    """Resume a parked gate in a *fresh* session — state survives restarts."""
    with loop_session(ctx.project.root) as saver:
        graph = build_loop_graph(ctx, saver)
        assert pending_interrupt(graph.get_state(cfg))  # type: ignore[arg-type]
        return graph.invoke(
            Command(resume={"decision": decision, "comments": comments}), cfg  # type: ignore[arg-type]
        )


def interrupt_payload(out: object) -> dict:
    assert isinstance(out, dict)
    parked = out.get("__interrupt__")
    assert parked, f"expected an interrupt, got keys {list(out)}"
    return parked[0].value  # type: ignore[attr-defined]


# ---------- full loop ----------


def test_full_loop_approve_end_to_end(tmp_path: Path):
    root = make_repo(tmp_path)
    dispatch = FakeDispatch(root)
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED))

    out = invoke(ctx, prepare_seed(ctx, None))
    payload = interrupt_payload(out)
    assert payload["gate"] == "completion"
    assert payload["summary"]["verdict"] == "APPROVED"
    assert payload["summary"]["batches"] == 1

    branch_sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "buildwright/f2_hub"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # gate-log leftovers (untracked) are the norm in real runs: they must not
    # keep the finalized worktree alive
    logs = ctx.worktree / "harness" / "logs" / "f2_hub"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "gate_traceability.log").write_text("VERDICT: PASS\n", encoding="utf-8")

    out2 = resume(ctx, "approve", "ship it")
    assert isinstance(out2, dict)
    assert out2["finalized"] is True

    # the work landed on main
    assert (root / "src" / "impl_T1.py").is_file()
    assert subprocess.run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", branch_sha, "main"],
        check=False,
        capture_output=True,
    ).returncode == 0
    # finalize cleaned up: worktree and merged branch are gone, commits remain
    assert not (root / ".buildwright" / "worktrees" / "f2_hub").exists()
    assert (
        subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "refs/heads/buildwright/f2_hub"],
            check=False,
            capture_output=True,
        ).returncode
        != 0
    )
    assert any("worktree removed" in line for line in out2["log"])
    assert any("branch deleted" in line for line in out2["log"])
    # APPROVAL only exists because the completion gate approved
    approval = (root / "harness" / "specs" / "f2_hub" / "APPROVAL").read_text()
    assert "ship it" in approval
    assert "completion gate" in approval
    # board + history
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "done"
    history = (root / "harness" / "progress" / "history.md").read_text()
    assert "### f2_hub —" in history
    assert "retro: 1 dispatches · 0 stalls · 0 restarts" in history
    # main left clean (harness hard rule)
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert status.stdout.strip() == ""


def test_spec_gate_approve_runs_the_feature(tmp_path: Path):
    """Phase 3 entry: a pending feature gets its spec, a human gate, then the loop."""
    root = make_repo(tmp_path, queue=True)
    dispatch = FakeDispatch(root, feature="f0_new")
    spec = ScriptedSpec(root, "f0_new")
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED), spec=spec, feature="f0_new")
    cfg = cfg_for("f0_new")

    out = invoke(ctx, prepare_seed(ctx, None), cfg)
    payload = interrupt_payload(out)
    assert payload["gate"] == "spec"  # parked at the SPEC gate, not completion
    # the spec trio was authored into the worktree and the board says spec_ready
    assert (ctx.worktree / "harness" / "specs" / "f0_new" / "tasks.md").is_file()
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "spec_ready"

    out2 = resume(ctx, "approve", "spec looks right", cfg)
    assert interrupt_payload(out2)["gate"] == "completion"  # it ran the whole loop
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "in_progress"  # not done yet (parked)
    assert any("spec looks right" in p for p in dispatch.prompts) is False  # spec, not impl

    out3 = resume(ctx, "approve", "ship it", cfg)
    assert isinstance(out3, dict)
    assert out3["finalized"] is True
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "done"


def test_spec_gate_reject_reworks_then_parks(tmp_path: Path):
    root = make_repo(tmp_path, queue=True)
    spec = ScriptedSpec(root, "f0_new")
    ctx = ctx_for(root, FakeDispatch(root, feature="f0_new"), ScriptedReview(APPROVED), spec=spec, feature="f0_new")
    cfg = cfg_for("f0_new")

    out = invoke(ctx, prepare_seed(ctx, None), cfg)
    assert interrupt_payload(out)["gate"] == "spec"

    out2 = resume(ctx, "reject", "split R1 into two requirements", cfg)
    assert interrupt_payload(out2)["gate"] == "spec"  # reworked, back at the gate
    assert any("split R1" in p for p in spec.prompts)  # feedback reached the spec-author

    out3 = resume(ctx, "reject", "still wrong", cfg)
    payload = interrupt_payload(out3)
    assert payload["gate"] == "parked"  # 2 rejections in a row → park blocked
    assert "spec rejected 2" in payload["reason"]

    # the human fixes the spec ON DISK, then approves: the revision SURVIVES —
    # no re-author (the park told them to revise it themselves); one approve
    # verifies the on-disk trio and runs the loop to the end
    spec_calls = len(spec.prompts)
    out4 = resume(ctx, "approve", "fixed it myself", cfg)
    assert interrupt_payload(out4)["gate"] == "completion"  # the loop ran to the end
    assert len(spec.prompts) == spec_calls  # the spec-author was NOT called again
    out5 = resume(ctx, "approve", "ship it", cfg)
    assert isinstance(out5, dict)
    assert out5["finalized"] is True


def test_spec_incomplete_redispatches_then_stalls_out(tmp_path: Path):
    root = make_repo(tmp_path, queue=True)
    spec = ScriptedSpec(root, "f0_new", writes=False)
    ctx = ctx_for(root, FakeDispatch(root, feature="f0_new"), ScriptedReview(APPROVED), spec=spec, feature="f0_new")
    ctx.max_batch_attempts = 2  # cap the stall loop quickly
    cfg = cfg_for("f0_new")

    out = invoke(ctx, prepare_seed(ctx, None), cfg)
    payload = interrupt_payload(out)
    assert payload["gate"] == "parked"
    assert "spec incomplete" in payload["reason"]
    # the re-dispatch carried the stall opening (Nothing was written)
    assert any("Nothing was written" in p for p in spec.prompts[1:])


def test_completion_gate_reject_loops_back(tmp_path: Path):
    root = make_repo(tmp_path)
    dispatch = FakeDispatch(root)
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED))

    out = invoke(ctx, prepare_seed(ctx, None))
    assert interrupt_payload(out)["gate"] == "completion"

    out2 = resume(ctx, "reject", "add tests for R1")
    assert interrupt_payload(out2)["gate"] == "completion"  # second pass reached it again
    # the reject feedback reached the implementer
    assert any("add tests for R1" in p for p in dispatch.prompts)

    out3 = resume(ctx, "approve", "now good")
    assert isinstance(out3, dict)
    assert out3["finalized"] is True
    assert "now good" in (root / "harness" / "specs" / "f2_hub" / "APPROVAL").read_text()


def test_reviewer_changes_twice_parks_then_recovers(tmp_path: Path):
    root = make_repo(tmp_path)
    dispatch = FakeDispatch(root)
    review = ScriptedReview(CHANGES, CHANGES, APPROVED)
    ctx = ctx_for(root, dispatch, review)

    out = invoke(ctx, prepare_seed(ctx, None))
    payload = interrupt_payload(out)
    assert payload["gate"] == "parked"
    assert "reviewer requested changes 2×" in payload["reason"]
    # park persists `blocked` to disk BEFORE parking
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "blocked"
    # the reviewer verdict artifact exists for every round
    assert (root / ".buildwright" / "worktrees" / "f2_hub" / "harness" / "progress" / "review_f2_hub.md").is_file()

    out2 = resume(ctx, "approve", "focus on R2")
    assert interrupt_payload(out2)["gate"] == "completion"
    assert any("Human resume note: focus on R2" in p for p in dispatch.prompts)

    out3 = resume(ctx, "approve")
    assert isinstance(out3, dict)
    assert out3["finalized"] is True
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "done"


def test_stall_protocol_reaches_cycle_cap(tmp_path: Path):
    root = make_repo(tmp_path)
    dispatch = FakeDispatch(root, writes=False)  # claims done, writes nothing
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED))

    out = invoke(ctx, prepare_seed(ctx, None))
    payload = interrupt_payload(out)
    assert payload["gate"] == "parked"
    assert "cycle cap" in payload["reason"]
    assert "no progress in 4 dispatches" in payload["reason"]

    with loop_session(root) as saver:
        graph = build_loop_graph(ctx, saver)
        state = graph.get_state(CFG).values  # type: ignore[arg-type]
    assert state["dispatches"] == 4
    assert state["restarts"] == 2  # two consecutive stalls -> fresh instance, twice
    assert state["stalls_total"] == 4
    # rejecting the parked gate leaves the feature blocked
    out2 = resume(ctx, "reject")
    assert isinstance(out2, dict)
    assert "__interrupt__" not in out2
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "blocked"


def test_init_gate_failures_park_with_gate_fails(tmp_path: Path):
    root = make_repo(tmp_path, init_sh="#!/bin/bash\necho 'boom'\nexit 1\n")
    dispatch = FakeDispatch(root)
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED))

    out = invoke(ctx, prepare_seed(ctx, None))
    payload = interrupt_payload(out)
    assert payload["gate"] == "parked"
    assert "init gate failed 3×" in payload["reason"]

    with loop_session(root) as saver:
        graph = build_loop_graph(ctx, saver)
        state = graph.get_state(CFG).values  # type: ignore[arg-type]
    assert state["gate_fails"] == {"init": 3}
    # each failed attempt fed the implementer the gate log tail
    assert any("init gate FAILED" in p for p in dispatch.prompts)


def test_cost_budget_parks_at_end_with_reason(tmp_path: Path):
    root = make_repo(
        tmp_path,
        tasks=("T1", "one", "T2", "two", "T3", "three", "T4", "four", "T5", "five"),
    )
    dispatch = FakeDispatch(root)
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED), max_tasks=3, max_cost_usd=0.01)

    out = invoke(ctx, prepare_seed(ctx, {"cost_usd": 0.5}))
    assert isinstance(out, dict)
    assert "__interrupt__" not in out
    assert not out.get("finalized")
    assert out["batch"] == ["T1", "T2", "T3"]
    assert "cost budget exhausted" in " ".join(out["log"])
    assert "$0.50 of $0.01" in " ".join(out["log"])


def test_run_limit_stops_clean_then_re_run_continues(tmp_path: Path):
    root = make_repo(
        tmp_path,
        tasks=("T1", "one", "T2", "two", "T3", "three", "T4", "four", "T5", "five"),
    )
    dispatch = FakeDispatch(root)
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED), max_tasks=3, max_batches=1)

    out = invoke(ctx, prepare_seed(ctx, None))
    assert isinstance(out, dict)
    assert "__interrupt__" not in out
    assert not out.get("finalized")
    assert out["batch"] == ["T4", "T5"]

    # a fresh invocation continues from the persisted state
    with loop_session(root) as saver:
        graph = build_loop_graph(ctx, saver)
        snap = graph.get_state(CFG)  # type: ignore[arg-type]
        assert not pending_interrupt(snap)
        seed = prepare_seed(ctx, dict(snap.values))
        assert seed["run_limit"] == 2
        out2 = graph.invoke(seed, CFG)  # type: ignore[arg-type]
    assert interrupt_payload(out2)["gate"] == "completion"
    assert dispatch.prompts[0].count("T1") >= 1
    assert "T4, T5" in dispatch.prompts[-1]
    out3 = resume(ctx, "approve")
    assert isinstance(out3, dict)
    assert out3["finalized"] is True


# ---------- gates (unit) ----------


def test_run_init_gate_ok_fail_and_marker(tmp_path: Path):
    root = make_repo(tmp_path)
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))

    ok = run_init_gate(ctx)
    assert ok.ok
    assert "green" in ok.log

    init = ctx.worktree / "harness" / "init.sh"
    init.write_text("#!/bin/bash\necho 'tests failed'\nexit 1\n", encoding="utf-8")
    fail = run_init_gate(ctx)
    assert not fail.ok
    assert "tests failed" in fail.feedback
    assert (ctx.worktree / "harness" / "logs" / "f2_hub" / "gate_init.log").is_file()

    # exit 0 but no [OK] marker is still a failure (EARS)
    init.write_text("#!/bin/bash\necho 'hmm'\n", encoding="utf-8")
    assert not run_init_gate(ctx).ok

    # absent script -> gate skipped, not fatal
    init.unlink()
    assert run_init_gate(ctx).ok


def test_run_init_gate_long_output_truncation_marker_is_not_failure(tmp_path: Path):
    """Sortida llarga: el sandbox trunca i afegeix el marcador d'archiu com a
    última línia — no pot amagar el [OK] del resum final (fals FAILED exit 0,
    S3/S4 farga-tui)."""
    root = make_repo(tmp_path, init_sh="#!/bin/bash\nseq 1 20000\necho '[OK]'\n")
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))

    outcome = run_init_gate(ctx)
    assert outcome.ok, outcome.log



def test_run_trace_gate_skips_and_fails(tmp_path: Path):
    root = make_repo(tmp_path)
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    assert run_trace_gate(ctx).ok  # not present -> skipped

    tools = ctx.worktree / "harness" / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    script = tools / "check-traceability.py"
    # `--all` green but the feature being completed uncovered -> gate fails
    script.write_text(
        "import sys\n"
        "args = sys.argv[1:]\n"
        "open('ran.txt', 'a').write(' '.join(args) + '\\n')\n"
        "KNOWN_FLAGS = ('--all', '--feature')\n"
        "raise SystemExit(1 if '--feature' in args else 0)\n",
        encoding="utf-8",
    )
    fail = run_trace_gate(ctx)
    assert not fail.ok
    assert "traceability-feature gate FAILED" in fail.feedback
    ran = (ctx.worktree / "ran.txt").read_text()
    assert "--all" in ran
    assert f"--feature {ctx.feature.name}" in ran

    # `--all` red -> the first pass fails and carries the feedback
    script.write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    fail = run_trace_gate(ctx)
    assert not fail.ok
    assert "traceability gate FAILED" in fail.feedback

    # old harness standard without --feature -> degrade to the --all pass
    script.write_text("print('all covered')\n", encoding="utf-8")
    assert run_trace_gate(ctx).ok


def test_run_audit_gate_levels(tmp_path: Path):
    root = make_repo(tmp_path)  # audit_level basic
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    basic = run_audit_gate(ctx)
    assert basic.ok
    assert "basic" in basic.log

    root = make_repo(tmp_path / "std", audit_level="standard")
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    # missing script -> skipped
    assert run_audit_gate(ctx).ok
    tools = ctx.worktree / "harness" / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "audit-security.sh").write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
    fail = run_audit_gate(ctx)
    assert not fail.ok
    assert "audit-security" in fail.feedback
    (tools / "audit-security.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    assert run_audit_gate(ctx).ok

    root = make_repo(tmp_path / "strict", audit_level="strict")
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    tools = ctx.worktree / "harness" / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "audit-security.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    # bench.sh missing is noted, not fatal
    strict = run_audit_gate(ctx)
    assert strict.ok
    assert "bench: not present" in strict.log
    (tools / "bench.sh").write_text("#!/bin/bash\nexit 2\n", encoding="utf-8")
    assert not run_audit_gate(ctx).ok


# ---------- artifact writers + fingerprint ----------


def test_set_feature_status_validates_schema(tmp_path: Path):
    root = make_repo(tmp_path)
    set_feature_status(root, "f2_hub", "done")
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "done"
    with pytest.raises(ValidationError):
        set_feature_status(root, "f2_hub", "finished")  # not a protocol status
    with pytest.raises(KeyError):
        set_feature_status(root, "nope", "done")


def test_worktree_fingerprint_is_content_aware(tmp_path: Path):
    root = make_repo(tmp_path)
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    wt = ctx.worktree
    base = worktree_fingerprint(wt)
    target = wt / "notes.txt"
    target.write_text("v1\n", encoding="utf-8")
    v1 = worktree_fingerprint(wt)
    assert v1 != base
    # same path, same `?? notes.txt` line, different content -> different hash
    target.write_text("v2 — completely different\n", encoding="utf-8")
    assert worktree_fingerprint(wt) != v1
    target.unlink()
    assert worktree_fingerprint(wt) == base


def test_seed_guards(tmp_path: Path):
    root = make_repo(tmp_path)
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    assert initial_seed(ctx)["batch"] == ["T1", "T2", "T3"]
    with pytest.raises(RuntimeError, match="already finalized"):
        prepare_seed(ctx, {"finalized": True})
    # no pending tasks -> nothing to run
    tasks = ctx.worktree / "harness" / "specs" / "f2_hub" / "tasks.md"
    tasks.write_text("- [x] T1: one\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="no pending tasks"):
        initial_seed(ctx)


def test_retro_line_counts():
    assert retro_line({"dispatches": 5, "stalls_total": 2, "restarts": 1}) == (
        "retro: 5 dispatches · 2 stalls · 1 restarts"
    )
    # cost appears only when the feature actually spent something
    assert retro_line({"dispatches": 1, "cost_usd": 0.01234}) == (
        "retro: 1 dispatches · 0 stalls · 0 restarts · $0.0123"
    )


def test_record_usage_prices_and_unpriced(tmp_path: Path):
    root = make_repo(tmp_path)
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))

    class _Usage:
        def __init__(self, i: int, o: int):
            self.input_tokens = i
            self.output_tokens = o

    # unpriced model: no fake $0.00 spent, delta stays 0
    assert ctx.record_usage("remote/zai-glm-flash", _Usage(1000, 500)) == 0.0

    # priced model: 0.5M in + 0.2M out at 2.0/4.0 $/Mtok = 1.8 USD
    ctx.registry._specs["remote/zai-glm-flash"].input_price = 2.0
    ctx.registry._specs["remote/zai-glm-flash"].output_price = 4.0
    delta = ctx.record_usage("remote/zai-glm-flash", _Usage(500_000, 200_000))
    assert delta == ctx.last_cost == 1.8
    assert ctx.record_usage("remote/zai-glm-flash", _Usage(0, 0)) == 0.0



# ---------- CLI ----------


def test_cli_run_parks_and_gate_approve_finalizes(tmp_path: Path, capsys):
    root = make_repo(tmp_path)
    dispatch = FakeDispatch(root)
    settings = Settings()

    cmd_harness_run(settings, None, 3, 10, 1, str(root), True, dispatch=dispatch, review=ScriptedReview(APPROVED))
    printed = capsys.readouterr().out
    assert "[completion gate] f2_hub" in printed

    cmd_harness_gate(settings, "approve", "lgtm after review", None, str(root))
    approval = (root / "harness" / "specs" / "f2_hub" / "APPROVAL").read_text()
    assert "lgtm after review" in approval
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert fl["features"][0]["status"] == "done"


def test_gauntlet_passes_and_reaches_completion(tmp_path: Path):
    """G1 script + G2/G3 verdict APPROVED → report with 4 PASS lines → completion."""
    root = make_repo(
        tmp_path, gauntlet_sh="#!/bin/bash\necho 'gauntlet: ok'\nexit 0\n"
    )
    gauntlet = ScriptedGauntlet(
        GauntletVerdict(verdict="APPROVED", g3_notes="conventions ok", summary="solid")
    )
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED), gauntlet=gauntlet)

    out = invoke(ctx, prepare_seed(ctx, None))
    payload = interrupt_payload(out)
    assert payload["gate"] == "completion"
    assert any("gauntlet: APPROVED" in line for line in out["log"])  # type: ignore[attr-defined]
    report = ctx.worktree / "harness" / "progress" / "gauntlet_f2_hub.md"
    text = report.read_text(encoding="utf-8")
    assert text.count("PASS") == 4
    assert "conventions ok" in text


def test_gauntlet_reject_feeds_back_then_passes(tmp_path: Path):
    root = make_repo(
        tmp_path, gauntlet_sh="#!/bin/bash\necho 'gauntlet: ok'\nexit 0\n"
    )
    gauntlet = ScriptedGauntlet(
        GauntletVerdict(
            verdict="REJECTED",
            g2_findings=["null device id crashes the gateway"],
            summary="one real finding",
        ),
        GauntletVerdict(verdict="APPROVED", summary="fixed"),
    )
    dispatch = FakeDispatch(root)
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED), gauntlet=gauntlet)

    out = invoke(ctx, prepare_seed(ctx, None))
    payload = interrupt_payload(out)
    assert payload["gate"] == "completion"
    # the finding reached the implementer as feedback
    assert any("null device id" in p for p in dispatch.prompts)


def test_gauntlet_absent_is_skipped(tmp_path: Path):
    root = make_repo(tmp_path)  # no gauntlet.sh
    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    out = invoke(ctx, prepare_seed(ctx, None))
    assert interrupt_payload(out)["gate"] == "completion"
    assert any("gauntlet: not installed" in line for line in out["log"])  # type: ignore[attr-defined]


def test_parallel_depends_on_blocks_selection(tmp_path: Path):
    """A pending feature whose deps are not done is not runnable."""
    root = make_repo(tmp_path, queue=True, parallel=True)
    fl_path = root / "harness" / "feature_list.json"
    fl = json.loads(fl_path.read_text())
    for f in fl["features"]:
        if f["name"] == "f0_new":
            f["depends_on"] = ["f2_hub"]  # f2_hub is in_progress, not done
    fl_path.write_text(json.dumps(fl, indent=2, ensure_ascii=False) + "\n")

    project = HarnessProject.load(root)
    from buildwright.cli import _select_features

    selected = _select_features(project, None, 5)
    assert [f.name for f in selected] == ["f2_hub"]  # f0_new blocked by dependency

    set_feature_status(root, "f2_hub", "done")
    project = HarnessProject.load(root)
    selected = _select_features(project, None, 5)
    assert {f.name for f in selected} == {"f0_new"}


def test_parallel_starts_both_features(tmp_path: Path, capsys):
    """parallel: true — in_progress + pending runnable start together."""
    root = make_repo(tmp_path, queue=True, parallel=True)
    settings = Settings()
    fakes = {
        "f2_hub": FakeDispatch(root, feature="f2_hub"),
        "f0_new": FakeDispatch(root, feature="f0_new"),
    }
    spec = ScriptedSpec(root, "f0_new")

    def dispatch(prompt: str) -> str:
        m = re.search(r"Feature: (\w+)", prompt)
        return fakes[m.group(1)](prompt)  # type: ignore[union-attr]

    cmd_harness_run(
        settings, None, 3, 10, 2, str(root), True,
        dispatch=dispatch, review=ScriptedReview(APPROVED), spec=spec,
    )
    out = capsys.readouterr().out
    assert "parallel: 2 features starting together" in out
    assert "[completion gate] f2_hub" in out  # in_progress ran its loop
    assert "[spec gate] f0_new" in out  # pending got its spec and parked
    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    statuses = {f["name"]: f["status"] for f in fl["features"]}
    assert statuses["f2_hub"] == "in_progress"  # parked at completion gate
    assert statuses["f0_new"] == "spec_ready"  # parked at spec gate


def test_real_trace_script_accepts_runtime_artifacts(tmp_path: Path):
    """Cross-repo regression: harness's real parser must accept the
    artifacts the runtime generates (spec trios + impl traceability tables) —
    both gate passes (`--all` and `--feature`) come out green."""
    root = make_repo(tmp_path)
    # a done sibling feature, as on any real board (--all gates done features)
    spec = root / "harness" / "specs" / "f1_gateway"
    spec.mkdir(parents=True)
    (spec / "requirements.md").write_text("R1: the gateway encodes records\n", encoding="utf-8")
    (spec / "design.md").write_text("# Design\n", encoding="utf-8")
    (spec / "tasks.md").write_text("- [x] T1: encode (refs R1)\n", encoding="utf-8")
    (root / "tests" / "test_gateway.py").write_text(
        "def test_encode_record():\n    assert True\n", encoding="utf-8"
    )
    prog = root / "harness" / "progress"
    prog.mkdir(parents=True, exist_ok=True)
    (prog / "impl_f1_gateway.md").write_text(
        "# impl f1_gateway\nfeature: f1_gateway\n\n## Traceability\n"
        "| Requirement | Test(s) | Implementation file(s) | Status |\n"
        "|-------------|---------|------------------------|--------|\n"
        "| R1 | test_encode_record | src/gateway.py | done |\n",
        encoding="utf-8",
    )
    # f2_hub's own table (in a real run the implementer writes it before the gate)
    (prog / "impl_f2_hub.md").write_text(
        "# impl f2_hub\nfeature: f2_hub\n\n## Traceability\n"
        "| Requirement | Test(s) | Implementation file(s) | Status |\n"
        "|-------------|---------|------------------------|--------|\n"
        "| R1 | test_hub_exists | src/hub.py | done |\n",
        encoding="utf-8",
    )
    fl_path = root / "harness" / "feature_list.json"
    fl = json.loads(fl_path.read_text(encoding="utf-8"))
    fl["features"].insert(
        0,
        {
            "id": 0,
            "name": "f1_gateway",
            "title": "Gateway",
            "description": "encodes records",
            "acceptance": ["A1: it encodes"],
            "status": "done",
        },
    )
    fl_path.write_text(json.dumps(fl, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tools = root / "harness" / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    shutil.copy(
        Path(__file__).parent / "fixtures" / "check-traceability.py",
        tools / "check-traceability.py",
    )
    git(root, "add", "-A")
    git(root, "commit", "-m", "done sibling + vendored real traceability script")

    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    outcome = run_trace_gate(ctx)
    assert outcome.ok, outcome.log
    assert "traceability: green" in outcome.log
    assert "traceability-feature: green" in outcome.log


LIVE_HARNESS = Path(__file__).parent.parent.parent / "harness"


@pytest.mark.skipif(
    not (LIVE_HARNESS / "templates" / "tools" / "check-traceability.py").is_file(),
    reason="harness checkout not present (CI stays hermetic)",
)
def test_live_harness_script_accepts_runtime_artifacts(tmp_path: Path):
    """Same contract as above but against the LIVE harness template —
    catches protocol drift the moment it lands on the other repo."""
    root = make_repo(tmp_path)
    spec = root / "harness" / "specs" / "f1_gateway"
    spec.mkdir(parents=True)
    (spec / "requirements.md").write_text("R1: the gateway encodes records\n", encoding="utf-8")
    (spec / "design.md").write_text("# Design\n", encoding="utf-8")
    (spec / "tasks.md").write_text("- [x] T1: encode (refs R1)\n", encoding="utf-8")
    (root / "tests" / "test_gateway.py").write_text(
        "def test_encode_record():\n    assert True\n", encoding="utf-8"
    )
    prog = root / "harness" / "progress"
    prog.mkdir(parents=True, exist_ok=True)
    (prog / "impl_f1_gateway.md").write_text(
        "# impl f1_gateway\nfeature: f1_gateway\n\n## Traceability\n"
        "| Requirement | Test(s) | Implementation file(s) | Status |\n"
        "|-------------|---------|------------------------|--------|\n"
        "| R1 | test_encode_record | src/gateway.py | done |\n",
        encoding="utf-8",
    )
    # f2_hub's own table (in a real run the implementer writes it before the gate)
    (prog / "impl_f2_hub.md").write_text(
        "# impl f2_hub\nfeature: f2_hub\n\n## Traceability\n"
        "| Requirement | Test(s) | Implementation file(s) | Status |\n"
        "|-------------|---------|------------------------|--------|\n"
        "| R1 | test_hub_exists | src/hub.py | done |\n",
        encoding="utf-8",
    )
    fl_path = root / "harness" / "feature_list.json"
    fl = json.loads(fl_path.read_text(encoding="utf-8"))
    fl["features"].insert(
        0,
        {
            "id": 0,
            "name": "f1_gateway",
            "title": "Gateway",
            "description": "encodes records",
            "acceptance": ["A1: it encodes"],
            "status": "done",
        },
    )
    fl_path.write_text(json.dumps(fl, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tools = root / "harness" / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    shutil.copy(
        LIVE_HARNESS / "templates" / "tools" / "check-traceability.py",
        tools / "check-traceability.py",
    )
    git(root, "add", "-A")
    git(root, "commit", "-m", "done sibling + live harness script")

    ctx = ctx_for(root, FakeDispatch(root), ScriptedReview(APPROVED))
    outcome = run_trace_gate(ctx)
    assert outcome.ok, outcome.log
    assert "traceability-feature: green" in outcome.log


def test_cli_queue_picks_pending_after_finalize(tmp_path: Path, capsys):
    """Phase 3 queue: in_progress first; after finalize the next pending runs."""
    root = make_repo(tmp_path, queue=True)
    settings = Settings()

    fakes = {
        "f2_hub": FakeDispatch(root, feature="f2_hub"),
        "f0_new": FakeDispatch(root, feature="f0_new"),
    }
    spec = ScriptedSpec(root, "f0_new")

    def dispatch(prompt: str) -> str:
        # route by the feature named in the dispatch header
        m = re.search(r"Feature: (\w+)", prompt)
        return fakes[m.group(1)](prompt)

    # 1. first invocation: f2_hub (in_progress) runs to its completion gate
    cmd_harness_run(settings, None, 3, 10, 2, str(root), True, dispatch=dispatch, review=ScriptedReview(APPROVED), spec=spec)
    out1 = capsys.readouterr().out
    assert "[completion gate] f2_hub" in out1
    assert "queue: 'f2_hub' waits at a human gate" in out1

    # 2. approve it → finalized; the queue does NOT keep going (gate was human)
    cmd_harness_gate(settings, "approve", "lgtm", None, str(root), dispatch=dispatch, review=ScriptedReview(APPROVED), spec=spec)

    # 3. next invocation: f0_new (pending) gets its spec → parked at the spec gate
    cmd_harness_run(settings, None, 3, 10, 2, str(root), True, dispatch=dispatch, review=ScriptedReview(APPROVED), spec=spec)
    out = capsys.readouterr().out
    assert "[spec gate] f0_new" in out

    # 4. approve the spec → whole loop → completion gate; approve → done
    cmd_harness_gate(settings, "approve", "spec ok", None, str(root), dispatch=dispatch, review=ScriptedReview(APPROVED), spec=spec)
    assert "[completion gate] f0_new" in capsys.readouterr().out
    cmd_harness_gate(settings, "approve", "ship", None, str(root), dispatch=dispatch, review=ScriptedReview(APPROVED), spec=spec)

    fl = json.loads((root / "harness" / "feature_list.json").read_text())
    assert {f["name"]: f["status"] for f in fl["features"]} == {
        "f0_new": "done",
        "f2_hub": "done",
    }


def test_cli_refuses_non_in_progress_features(tmp_path: Path):
    root = make_repo(tmp_path)
    set_feature_status(root, "f2_hub", "blocked")
    settings = Settings()
    # explicit --feature reaches the per-feature status guard
    with pytest.raises(RuntimeError, match="blocked"):
        cmd_harness_run(settings, "f2_hub", 3, 10, 1, str(root), True)
    set_feature_status(root, "f2_hub", "done")
    with pytest.raises(RuntimeError, match="in_progress"):
        cmd_harness_run(settings, "f2_hub", 3, 10, 1, str(root), True)
    # without --feature, a board with no in_progress feature is refused up front
    with pytest.raises(RuntimeError, match="queue is empty"):
        cmd_harness_run(settings, None, 3, 10, 1, str(root), True)


def test_cli_gate_without_worktree_errors(tmp_path: Path):
    root = make_repo(tmp_path)
    settings = Settings()
    root_arg = str(root)
    with pytest.raises(RuntimeError, match="no feature with a buildwright worktree"):
        cmd_harness_gate(settings, "approve", "", None, root_arg)


def test_gauntlet_park_fix_order_resumes_and_finalizes(tmp_path: Path):
    """fix at a gauntlet park: the order reaches the implementer, caps reset."""
    root = make_repo(
        tmp_path, gauntlet_sh="#!/bin/bash\necho 'gauntlet: ok'\nexit 0\n"
    )
    gauntlet = ScriptedGauntlet(
        GauntletVerdict(
            verdict="REJECTED",
            g2_findings=["overflow escapes the TaxonomyError contract"],
            summary="round 1",
        ),
        GauntletVerdict(verdict="REJECTED", g2_findings=["still broken"], summary="round 2"),
        GauntletVerdict(verdict="APPROVED", summary="fixed"),
    )
    dispatch = FakeDispatch(root)
    ctx = ctx_for(root, dispatch, ScriptedReview(APPROVED), gauntlet=gauntlet)

    out = invoke(ctx, prepare_seed(ctx, None))
    payload = interrupt_payload(out)
    assert payload["gate"] == "parked"
    assert "gauntlet rejected" in payload["reason"]

    out2 = resume(ctx, "fix", "guard the float conversion, add regressions")
    # the fix order reached the implementer verbatim
    assert any(
        "Human fix order: guard the float conversion" in p for p in dispatch.prompts
    )
    # the gauntlet re-ran with reset caps and approved → completion gate
    assert interrupt_payload(out2)["gate"] == "completion"

    out3 = resume(ctx, "approve", "verified by hand")
    assert isinstance(out3, dict)
    assert out3["finalized"] is True


def test_spec_gate_fix_reworks_the_spec(tmp_path: Path):
    """fix at the spec gate behaves as reject-with-comments (re-author)."""
    root = make_repo(tmp_path, queue=True)
    spec = ScriptedSpec(root, "f0_new")
    ctx = ctx_for(
        root,
        FakeDispatch(root, feature="f0_new"),
        ScriptedReview(APPROVED),
        spec=spec,
        feature="f0_new",
    )
    cfg = cfg_for("f0_new")

    out = invoke(ctx, prepare_seed(ctx, None), cfg)
    assert interrupt_payload(out)["gate"] == "spec"

    out2 = resume(ctx, "fix", "split R1 into two requirements", cfg)
    assert interrupt_payload(out2)["gate"] == "spec"  # reworked, back at the gate
    assert any("split R1" in p for p in spec.prompts)  # order reached the spec-author


# ---------- dispatch prompt: project rules ----------


def test_dispatch_prompt_carries_project_rules(tmp_path: Path):
    """The worker never reads docs on its own — the prompt must carry the rules.

    Regression for the mcp-plane S1/S2 incidents: mock backends in recorded
    demos, feature_list edits by the worker, scratch files left behind.
    """
    from buildwright.loop import _dispatch_prompt
    from buildwright.runtime import Task

    root = make_repo(tmp_path)
    ctx = ctx_for(root, dispatch=lambda p: "done", review=ScriptedReview(APPROVED))
    batch = [Task(task_id="T1", text="one", done=False)]

    prompt = _dispatch_prompt(ctx, {}, batch)

    assert "docs/conventions.md" in prompt
    assert "docs/slicing-protocol.md" in prompt
    assert "never fabricate mock backends" in prompt
    assert "feature_list.json" in prompt
    assert "blocked" in prompt


# ---------- parent-with-slices, trio note, settings anchor ----------


def test_parent_with_slices_parks_instead_of_implementing(tmp_path: Path):
    """A parent feature gates the slice map; it never enters implement_batch
    (dispatching its gating tasks would cycle-cap on 'close at last slice')."""
    root = make_repo(tmp_path, queue=True)
    fl = root / "harness" / "feature_list.json"
    data = json.loads(fl.read_text(encoding="utf-8"))
    data["features"].append(
        {
            "id": 9,
            "name": "f0_slice",
            "title": "a slice of f0_new",
            "description": "child feature",
            "acceptance": ["it works"],
            "status": "pending",
            "part_of": "f0_new",
        }
    )
    fl.write_text(json.dumps(data), encoding="utf-8")
    dispatch = FakeDispatch(root, feature="f0_new")
    ctx = ctx_for(
        root, dispatch, ScriptedReview(APPROVED),
        spec=ScriptedSpec(root, "f0_new"), feature="f0_new",
    )
    cfg = cfg_for("f0_new")

    out = invoke(ctx, prepare_seed(ctx, None), cfg)
    payload = interrupt_payload(out)
    assert payload["gate"] == "spec"
    out2 = resume(ctx, "approve", "map looks good", cfg)
    payload2 = interrupt_payload(out2)
    assert payload2["gate"] == "parked"
    assert "slice map approved" in payload2["reason"]
    assert "f0_slice" in payload2["reason"]
    assert dispatch.prompts == []  # the worker was never dispatched


def test_spec_author_reports_trio_bytes_not_return_chars(tmp_path: Path):
    """The loop log reports what the author WROTE (files), not its return prose."""
    root = make_repo(tmp_path)
    ctx = ctx_for(root, lambda p: "done", ScriptedReview(APPROVED))
    from buildwright.loop import _trio_note

    base = ctx.worktree / "harness" / "specs" / ctx.feature.name
    names = ("requirements.md", "design.md", "tasks.md")
    before = sum((base / n).stat().st_size for n in names if (base / n).is_file())
    assert _trio_note(ctx) == f"{before} bytes trio"
    for name in names:
        (base / name).write_text("x" * 100 + "\n", encoding="utf-8")
    assert _trio_note(ctx) == "303 bytes trio"


def test_make_context_anchors_env_file_to_project_root(tmp_path: Path, monkeypatch):
    """Settings resolve from the PROJECT's .env, never from an accidental cwd."""
    root = make_repo(tmp_path)
    (root / ".env").write_text("BW_REQUEST_LIMIT=99\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # a cwd with no .env at all
    ctx = ctx_for(root, lambda p: "done", ScriptedReview(APPROVED))
    assert ctx.settings.request_limit == 99


# ---------- parent auto-close + feature_list lock ----------


def test_autoclose_parent_closes_when_last_slice_done(tmp_path: Path):
    from buildwright.harness import HarnessProject
    from buildwright.loop import autoclose_parent

    root = make_repo(tmp_path)
    fl = root / "harness" / "feature_list.json"
    data = json.loads(fl.read_text(encoding="utf-8"))
    data["features"] += [
        {
            "id": 8,
            "name": "f2_parent",
            "title": "parent of two slices",
            "description": "gates the map",
            "acceptance": ["closed by evidence"],
            "status": "in_progress",
        },
        {
            "id": 9,
            "name": "f2_slice_a",
            "title": "slice a",
            "description": "",
            "acceptance": ["a"],
            "status": "done",
            "part_of": "f2_parent",
        },
        {
            "id": 10,
            "name": "f2_slice_b",
            "title": "slice b",
            "description": "",
            "acceptance": ["b"],
            "status": "pending",
            "part_of": "f2_parent",
        },
    ]
    fl.write_text(json.dumps(data), encoding="utf-8")

    project = HarnessProject.load(root)
    slice_b = next(f for f in project.feature_list.features if f.name == "f2_slice_b")
    # slice a done, slice b still pending -> parent waits
    assert autoclose_parent(project, "f2_slice_a") is None
    # the REAL path flips status on DISK only; the in-memory snapshot stays
    # stale (set_feature_status doesn't mutate it) — the parent must still
    # close by re-reading the evidence (farga-tui S5 regression)
    from buildwright.loop import set_feature_status

    set_feature_status(root, "f2_slice_b", "done")
    assert slice_b.status == "pending"  # stale snapshot, as in the loop
    note = autoclose_parent(project, "f2_slice_b")
    assert note is not None
    assert "auto-closed" in note
    assert "f2_parent" in note
    fresh = HarnessProject.load(root)
    parent = next(f for f in fresh.feature_list.features if f.name == "f2_parent")
    assert parent.status == "done"


def test_autoclose_ignores_plain_features(tmp_path: Path):
    from buildwright.harness import HarnessProject
    from buildwright.loop import autoclose_parent

    root = make_repo(tmp_path)
    project = HarnessProject.load(root)
    assert autoclose_parent(project, "f2_hub") is None  # no part_of anywhere


def test_worktree_locks_feature_list_readonly(tmp_path: Path):
    """The worker never edits feature_list.json — enforced at the OS level.

    Observed in the wild (mcp-plane S1): the worker flipped itself to `done`
    against explicit instructions.
    """
    import os
    import stat

    root = make_repo(tmp_path)
    ctx = ctx_for(root, lambda p: "done", ScriptedReview(APPROVED))
    fl = ctx.worktree / "harness" / "feature_list.json"
    assert fl.is_file()
    mode = stat.S_IMODE(fl.stat().st_mode)
    assert mode & 0o222 == 0, f"feature_list.json is writable (mode {oct(mode)})"
    assert os.access(fl, os.R_OK)  # still readable for the worker's context


def test_request_limit_default_leaves_headroom_for_tool_heavy_batches():
    """50 requests starve tool-heavy batches (2 tasks ≈ dozens of tool calls);
    the default must leave headroom while keeping the runaway-loop guard."""
    from buildwright.config import Settings

    assert Settings().request_limit == 150

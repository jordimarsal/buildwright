from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from langgraph.types import Command, RunnableConfig

from . import debrief_log, runlog
from .agents import SliceProposal, Wright
from .config import ROLES, Settings
from .economics import (
    aggregate as _aggregate,
)
from .economics import (
    fetch_traces as _fetch_traces,
)
from .economics import (
    price as _price,
)
from .economics import (
    read_gates as _read_gates,
)
from .graph import build_graph
from .harness import Feature, HarnessProject, format_status
from .loop import (
    GauntletVerdict,
    LoopContext,
    LoopState,
    ReviewVerdict,
    build_loop_graph,
    loop_session,
    make_context,
    pending_interrupt,
    prepare_seed,
    retro_line,
)
from .observability import get_tracer
from .registry import ModelRegistry
from .roles_apply import (
    Candidate,
    PlanChange,
    apply_changes,
    canonical_role,
    parse_proposals,
    validate_candidates,
)

# one wording per flag, shared by the sibling subcommands that declare it
_YES_HELP = "skip the confirmation prompt"
_PATH_HELP = "project root (default: cwd)"
_FEATURE_HELP = "which parked feature (when several)"


def _wright(settings: Settings) -> Wright:
    registry = ModelRegistry.load(settings.models_file)
    return Wright(settings=settings, registry=registry)


def cmd_models(settings: Settings) -> None:
    registry = ModelRegistry.load(settings.models_file)
    for kind in ("local", "remote"):
        print(f"\n{kind.upper()}")
        for s in registry.list(kind):
            key = f"  [key: {s.api_key_env}]" if s.api_key_env else ""
            print(f"  {s.id:<24} {s.label}{key}")


def cmd_roles(settings: Settings) -> None:
    ModelRegistry.load(settings.models_file)  # validates the file
    print("\nrole         model-id                model wire")
    registry = ModelRegistry.load(settings.models_file)
    for role in ROLES:
        model_id = settings.role_model(role)
        wire = registry.spec(model_id).model or model_id.split("/", 1)[1]
        print(f"{role:<12} {model_id:<24} {wire}")


# ---------- roles apply / set: the human gate closing the debrief loop ----------


def _model_known(registry: ModelRegistry, model_id: str) -> bool:
    try:
        registry.spec(model_id)
    except KeyError:
        return False
    return True


def _runtime_roles_active(root: Path) -> bool:
    """Future-D1 guard: a harness/runtime.yaml `roles:` key wins over .env."""
    cfg = root / "harness" / "runtime.yaml"
    if not cfg.is_file():
        return False
    data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    return "roles" in data


def _read_proposal(path: str | None) -> str:
    if path and path != "-":
        return Path(path).read_text(encoding="utf-8")
    return sys.stdin.read()


def _refuse(messages: list[str]) -> None:
    for message in messages:
        print(f"refused: {message}", file=sys.stderr)
    raise SystemExit(2)


def _validated_changes(settings: Settings, candidates: list[Candidate]) -> list[PlanChange]:
    registry = ModelRegistry.load(settings.models_file)
    changes, refusals = validate_candidates(
        candidates,
        known_roles=ROLES,
        model_known=lambda mid: _model_known(registry, mid),
        known_model_ids=lambda: ", ".join(sorted(s.id for s in registry.list())),
        current_of=settings.role_model,
        env_has=lambda name: bool(os.environ.get(name)),
        runtime_roles_active=_runtime_roles_active(Path.cwd()),
    )
    if refusals:
        _refuse(refusals)
    return changes


def _gate_and_write(changes: list[PlanChange], yes: bool) -> None:
    """The gate: show the change and its evidence, ask, then write .env once."""
    active = [c for c in changes if not c.noop]
    for i, ch in enumerate(active, 1):
        print(f"change {i}/{len(active)}  role={ch.role}")
        print(f"  {ch.current} → {ch.target}")
        for why in ch.why:
            print(f"  {why}")
        if ch.env_wins:
            print(
                f"  warning: {ch.role_env} is set in your environment and wins over .env — unset it"
            )
    for ch in changes:
        if ch.noop:
            print(f"no-op: {ch.role_env} already holds {ch.target}")
    if not active:
        return
    if not yes and input(f"apply {len(active)} change(s) to .env? [y/N] ").strip().lower() not in (
        "y",
        "yes",
    ):
        print("nothing written (declined)")
        return
    changed, created = apply_changes(Path(".env"), active)
    suffix = " (created)" if created else ""
    print(f".env: {changed} line(s) updated{suffix}")


def cmd_roles_apply(settings: Settings, path: str | None, yes: bool) -> None:
    """Apply debrief's routing.propose output: parse, validate, gate, write .env."""
    result = parse_proposals(_read_proposal(path))
    if result.conflicts:
        _refuse(list(result.conflicts))
    if not result.candidates:
        saw = ", ".join(f"{kind}×{n}" for kind, n in sorted(result.saw.items()))
        _refuse(
            [
                f"no '+ BW_ROLE_<ROLE>=<model>' lines in the input (saw: {saw or 'nothing recognizable'})"
            ]
        )
    _gate_and_write(_validated_changes(settings, list(result.candidates)), yes)


def cmd_roles_set(settings: Settings, assignment: str, yes: bool) -> None:
    """Direct form without a proposal: `roles set worker=remote/zai-glm-flash`."""
    raw, sep, model = assignment.partition("=")
    if not sep or not raw.strip() or not model.strip():
        _refuse(["expected ROLE=MODEL (e.g. worker=remote/zai-glm-flash)"])
    role, role_env = canonical_role(raw.strip())
    candidate = Candidate(role=role, role_env=role_env, model=model.strip())
    _gate_and_write(_validated_changes(settings, [candidate]), yes)


def cmd_ask(settings: Settings, task: str) -> None:
    board = _wright(settings)
    graph = build_graph(board)
    tracer = get_tracer(settings)

    with tracer.span("buildwright.ask", task=task):
        state = graph.invoke({"task": task})

    plan = state["plan"]
    print("\n--- plan", f"({settings.role_model('planner')}) ---")
    for i, step in enumerate(plan.steps, 1):
        print(f"  {i}. {step}")
    print("\n--- answer", f"({settings.role_model('worker')}) ---")
    print(state["answer"])
    review = state["review"]
    print(f"\n--- review ({settings.role_model('reviewer')}): {review.verdict} ---")
    print(f"  {review.comments}")


def cmd_harness_status(settings: Settings, path: str | None) -> None:
    project = HarnessProject.detect(Path(path) if path else None)
    registry = ModelRegistry.load(settings.models_file)
    print(format_status(project, settings, registry))


def _default_feature(project: HarnessProject) -> Feature:
    """The first runnable feature, in protocol priority order."""
    for status in ("in_progress", "spec_ready"):
        found = project.by_status(status)
        if found:
            return found[0]
    pending = project.by_status("pending")
    if not pending:
        raise RuntimeError("no feature to run — the queue is empty (all features done?)")
    return pending[0]


def _select_feature(project: HarnessProject, feature: str | None) -> Feature:
    if feature:
        feat = next((f for f in project.feature_list.features if f.name == feature), None)
        if feat is None:
            raise KeyError(f"feature '{feature}' not found in {project.root}")
    else:
        feat = _default_feature(project)
    if feat.status == "blocked":
        raise RuntimeError(
            f"feature '{feat.name}' is blocked — resume it with "
            "`buildwright harness approve` (or set it in_progress manually)"
        )
    if feat.status not in ("in_progress", "pending", "spec_ready"):
        raise RuntimeError(
            f"feature '{feat.name}' is '{feat.status}'; the loop only executes "
            "in_progress, pending or spec_ready features"
        )
    return feat


def _confirm(ctx: LoopContext, seed: LoopState, yes: bool) -> None:
    level = ctx.project.feature_list.project.audit_level
    print(f"\nfeature       {ctx.feature.name} — {ctx.feature.title}")
    if ctx.feature.status == "pending":
        print("phase         spec — the spec-author writes the trio, then a human gate")
        print(f"spec-author   {ctx.settings.role_model('planner')}")
        print(f"worktree      {ctx.worktree}")
        print(f"gates         spec gate (human) · init.sh · traceability · audit ({level})")
        if not yes and input("proceed? [y/N] ").strip().lower() != "y":
            print("aborted")
            raise SystemExit(0)
        return
    print(
        f"batch         {', '.join(str(b) for b in seed.get('batch', []))} "
        f"(size <= {ctx.max_tasks}, budget {seed.get('run_limit')} batches)"
    )
    print(f"worktree      {ctx.worktree}")
    print(f"implementer   {ctx.settings.role_model('worker')}")
    print(f"reviewer      {ctx.settings.role_model('reviewer')}")
    print(f"gates         init.sh · check-traceability.py · audit ({level})")
    if not yes and input("proceed? [y/N] ").strip().lower() != "y":
        print("aborted")
        raise SystemExit(0)


def _select_features(project: HarnessProject, feature: str | None, budget: int) -> list[Feature]:
    """Features to run this invocation.

    Sequential (default): the loop re-selects after every finalize, so one
    feature at a time. Parallel (`parallel: true`): up to `budget` runnable
    features start together — `in_progress` first, then `pending` whose
    `depends_on` are all done.
    """
    if feature:
        found = _select_feature(project, feature)
        return [found]
    if not project.feature_list.project.parallel:
        return [_select_feature(project, None)]
    done = {f.name for f in project.feature_list.features if f.status == "done"}
    runnable = [
        f
        for f in project.feature_list.features
        if f.status in ("in_progress", "spec_ready") or (f.status == "pending" and f.runnable(done))
    ]
    if not runnable:
        raise RuntimeError("no feature to run — the queue is empty (all features done?)")
    return runnable[:budget]


def _debrief_sink(
    settings: Settings, project: HarnessProject, feature_name: str
) -> debrief_log.DebriefSink:
    """The episode sink for one feature: resume its open log when a previous
    invocation left one unfinished (parked at a human gate), else open a fresh
    exec dir. The path resolution lives in ONE place — debrief_log._debrief_sink_at
    (a closed episode must never be resumed; exec ids are minute-precise)."""
    base = settings.debrief_root or (project.root / "artifacts")
    project_name = project.feature_list.project.name
    roles = {
        "planner": settings.role_model("planner"),
        "worker": settings.role_model("worker"),
        "reviewer": settings.role_model("reviewer"),
    }
    return debrief_log._debrief_sink_at(base, project_name, feature_name, roles)


def _run_one_feature(
    settings: Settings,
    project: HarnessProject,
    feat: Feature,
    max_tasks: int,
    max_batches: int,
    yes: bool,
    dispatch: Callable[[str], str] | None,
    review: Callable[[str], ReviewVerdict] | None,
    spec: Callable[[str], str] | None,
    gauntlet: Callable[[str], GauntletVerdict] | None,
    auto: bool = False,
) -> bool:
    """Run one feature to its next stopping point; True when it finalized."""
    ctx = make_context(
        project,
        feat.name,
        max_tasks=max_tasks,
        max_batches=max_batches,
        dispatch=dispatch,
        review=review,
        spec=spec,
        gauntlet=gauntlet,
        auto=auto,
    )
    # debrief evidence: headers go down now (feature + role routing known), step
    # lines stream from the loop nodes, result: closes the episode at finalize.
    ctx.debrief = _debrief_sink(settings, project, feat.name)
    tracer = get_tracer(settings)
    with (
        loop_session(project.root) as saver,
        tracer.span("buildwright.harness.loop", feature=feat.name),
    ):
        graph = build_loop_graph(ctx, saver)
        cfg: RunnableConfig = {"configurable": {"thread_id": feat.name}}
        snap = graph.get_state(cfg)
        if pending_interrupt(snap):
            raise RuntimeError(
                f"feature '{feat.name}' is parked at a human gate — resume with "
                "`buildwright harness approve` or `buildwright harness reject`"
            )
        if snap.next:
            print("resuming an interrupted run (previous invocation did not finish)")
            runlog.emit(f"run: resuming interrupted run — {feat.name}", project.root)
            out: dict[str, Any] = graph.invoke(None, cfg)
        else:
            seed = prepare_seed(ctx, dict(snap.values) if snap.values else None)
            _confirm(ctx, seed, yes or auto)
            runlog.emit(
                f"run: {feat.name} — planner {settings.role_model('planner')} · "
                f"worker {settings.role_model('worker')} · "
                f"reviewer {settings.role_model('reviewer')}",
                project.root,
            )
            out = graph.invoke(seed, cfg)
    _print_result(ctx, out)
    return bool(isinstance(out, dict) and out.get("finalized"))


@dataclass(frozen=True)
class _RunOptions:
    """One `harness run` invocation's knobs, so the queue helpers stay small."""

    settings: Settings
    max_tasks: int
    max_batches: int
    features: int
    path: str | None
    yes: bool
    dispatch: Callable[[str], str] | None = None
    review: Callable[[str], ReviewVerdict] | None = None
    spec: Callable[[str], str] | None = None
    gauntlet: Callable[[str], GauntletVerdict] | None = None
    auto: bool = False

    def detect(self) -> HarnessProject:
        return HarnessProject.detect(Path(self.path) if self.path else None)

    def run(self, project: HarnessProject, feat: Feature) -> bool:
        """Run one feature to its next stopping point; True when it finalized."""
        return _run_one_feature(
            self.settings,
            project,
            feat,
            self.max_tasks,
            self.max_batches,
            self.yes or self.auto,
            self.dispatch,
            self.review,
            self.spec,
            self.gauntlet,
            auto=self.auto,
        )


def _reselect(
    opts: _RunOptions, feature: str | None, limit: int
) -> tuple[HarnessProject, list[Feature]] | None:
    """Re-select on fresh disk state; None when --auto must swallow an empty/refused queue."""
    project = opts.detect()
    try:
        selected = _select_features(project, feature, limit)
    except RuntimeError as exc:
        if not opts.auto:
            raise
        print(f"\nqueue: {exc}")
        return None
    return project, selected


def _run_queued(opts: _RunOptions, feature: str | None) -> None:
    """Sequential queue: one feature at a time, re-selecting after every finalize."""
    done = 0
    while True:
        if not opts.auto and done >= max(1, opts.features):
            return
        picked = _reselect(opts, feature, 1)
        if picked is None:
            return
        project, (feat,) = picked
        finalized = opts.run(project, feat)
        done += 1
        if feature:
            return  # explicit --feature: exactly one, even if it just finished
        if not finalized:
            print(f"\nqueue: '{feat.name}' waits at a human gate — stopping here")
            return


def _run_together(opts: _RunOptions, project: HarnessProject, selected: list[Feature]) -> None:
    """Start the selected features together, one thread each (one worktree each)."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        futures = {pool.submit(opts.run, project, feat): feat for feat in selected}
        for future, feat in futures.items():
            if not future.result():
                print(f"\nqueue: '{feat.name}' waits at a human gate — stopping here")


def _run_parallel(opts: _RunOptions, feature: str | None) -> None:
    """Parallel queue: independent features, one wave per invocation unless --auto."""
    while True:
        picked = _reselect(opts, feature, max(1, opts.features))
        if picked is None:
            return
        project, selected = picked
        if not selected:
            return
        print(f"parallel: {len(selected)} features starting together")
        _run_together(opts, project, selected)
        if feature or not opts.auto:
            return


def cmd_harness_run(
    settings: Settings,
    feature: str | None,
    max_tasks: int,
    max_batches: int,
    features: int,
    path: str | None,
    yes: bool,
    dispatch: Callable[[str], str] | None = None,
    review: Callable[[str], ReviewVerdict] | None = None,
    spec: Callable[[str], str] | None = None,
    gauntlet: Callable[[str], GauntletVerdict] | None = None,
    auto: bool = False,
) -> None:
    """Phase 3: the feature queue — spec gate, batches, hard gates, human gates.

    One invocation processes up to `features` features. Sequential by default
    (re-select after every finalize, stopping at any human gate); with
    `parallel: true` the selected features start together, one worktree each —
    main-repo mutations are serialized through MAIN_LOCK.
    """
    opts = _RunOptions(
        settings=settings,
        max_tasks=max_tasks,
        max_batches=max_batches,
        features=features,
        path=path,
        yes=yes,
        dispatch=dispatch,
        review=review,
        spec=spec,
        gauntlet=gauntlet,
        auto=auto,
    )
    try:
        project = opts.detect()
        selected = _select_features(project, feature, max(1, features))
    except RuntimeError as exc:
        if not auto:
            raise
        print(f"queue: {exc}")
        return

    if len(selected) == 1 or not project.feature_list.project.parallel:
        _run_queued(opts, feature)
    else:
        _run_parallel(opts, feature)


def _apply_slice_to_feature_list(
    feature_list_data: dict[str, Any], proposal: SliceProposal
) -> dict[str, Any]:
    """Append the proposed features with the next ids, deduping name slugs.

    Pure: returns the new feature_list data (protocol v1 keys preserved).
    """
    features = feature_list_data.setdefault("features", [])
    existing_names = {f["name"] for f in features}
    next_id = max((f.get("id", 0) for f in features), default=0) + 1
    for sliced in proposal.features:
        name = sliced.name
        suffix = 2
        while name in existing_names:
            name = f"{sliced.name}_{suffix}"
            suffix += 1
        existing_names.add(name)
        features.append(
            {
                "id": next_id,
                "name": name,
                "title": sliced.title,
                "description": sliced.description,
                "acceptance": sliced.acceptance,
                "status": "pending",
            }
        )
        next_id += 1
    return feature_list_data


def cmd_harness_slice(
    settings: Settings,
    path: str | None,
    apply: bool,
    dispatch: Callable[[str], str] | None = None,
) -> None:
    """Slice the concept into a proposed feature list via the planner role.

    Writes `.farga/feature-proposal.json`; `--apply` merges it into
    harness/feature_list.json (pending features appended after existing ones).
    Refuses while features are in_progress or blocked.
    """
    project = HarnessProject.detect(Path(path) if path else None)
    busy = [f.name for f in project.feature_list.features if f.status in ("in_progress", "blocked")]
    if busy:
        raise RuntimeError("cannot slice while features are in flight: " + ", ".join(busy))
    concept_path = project.root / "concept.md"
    if not concept_path.is_file():
        raise RuntimeError("no concept.md — write the concept first")
    concept = concept_path.read_text(encoding="utf-8")
    board_state = (
        "\n".join(f"- {f.name} [{f.status}]: {f.title}" for f in project.feature_list.features)
        or "(empty board)"
    )
    # The slicer must know what ALREADY EXISTS: without the project tree it
    # re-proposes implemented work (it only sees board names, not contents).
    try:
        tracked = subprocess.run(
            ["git", "ls-files"],
            cwd=project.root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        existing_files = "\n".join(f"  {path}" for path in tracked[:200])
        files_section = (
            "EXISTING PROJECT FILES (already implemented — your slices must "
            f"add value beyond these):\n{existing_files}"
        )
    except (subprocess.CalledProcessError, OSError):
        files_section = ""
    prompt = f"CONCEPT:\n{concept}\n\nCURRENT BOARD:\n{board_state}\n\n{files_section}"

    tracer = get_tracer(settings)
    with tracer.span("buildwright.harness.slice"):
        if dispatch is not None:
            proposal = SliceProposal.model_validate_json(dispatch(prompt))
        else:
            agent = _wright(settings).slicer()
            proposal = agent.run_sync(prompt).output

    proposal_path = project.root / ".farga" / "feature-proposal.json"
    proposal_path.parent.mkdir(parents=True, exist_ok=True)
    proposal_path.write_text(proposal.model_dump_json(indent=2), encoding="utf-8")
    print(f"slice proposal written: {proposal_path} ({len(proposal.features)} features)")
    for feature in proposal.features:
        print(f"  - {feature.name}: {feature.title}")
    print("review it, then `buildwright harness slice --apply` to add them")

    if apply:
        board_path = project.root / "harness" / "feature_list.json"
        feature_list_data = json.loads(board_path.read_text(encoding="utf-8"))
        _apply_slice_to_feature_list(feature_list_data, proposal)
        board_path.write_text(
            json.dumps(feature_list_data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"applied: {len(proposal.features)} features added to the board")


def cmd_harness_gate(
    settings: Settings,
    decision: str,
    comments: str,
    feature: str | None,
    path: str | None,
    dispatch: Callable[[str], str] | None = None,
    review: Callable[[str], ReviewVerdict] | None = None,
    spec: Callable[[str], str] | None = None,
    gauntlet: Callable[[str], GauntletVerdict] | None = None,
) -> None:
    """Resume a parked gate: approve/fix continue (comments steer the
    implementer), reject aborts (at the spec gate it re-authors instead)."""
    project = HarnessProject.detect(Path(path) if path else None)
    worktrees = project.root / ".buildwright" / "worktrees"
    candidates = [
        f
        for f in project.feature_list.features
        if f.status in ("in_progress", "blocked", "spec_ready")
        and (worktrees / f.name).is_dir()
        and (feature is None or f.name == feature)
    ]
    if not candidates:
        raise RuntimeError(
            "no feature with a buildwright worktree to resume"
            + (f" (feature '{feature}')" if feature else "")
        )
    tracer = get_tracer(settings)
    with (
        loop_session(project.root) as saver,
        tracer.span("buildwright.harness.gate", decision=decision),
    ):
        parked: list[tuple[LoopContext, Any]] = []
        for feat in candidates:
            ctx = make_context(
                project,
                feat.name,
                dispatch=dispatch,
                review=review,
                spec=spec,
                gauntlet=gauntlet,
            )
            ctx.debrief = _debrief_sink(settings, project, feat.name)
            graph = build_loop_graph(ctx, saver)
            snap = graph.get_state({"configurable": {"thread_id": feat.name}})
            if pending_interrupt(snap):
                parked.append((ctx, graph))
        if not parked:
            raise RuntimeError(f"no parked gate — nothing to {decision}")
        if len(parked) > 1:
            names = ", ".join(c.feature.name for c, _ in parked)
            raise RuntimeError(f"multiple parked gates ({names}) — pass --feature")
        ctx, graph = parked[0]
        cfg: RunnableConfig = {"configurable": {"thread_id": ctx.feature.name}}
        out: dict[str, Any] = graph.invoke(
            Command(resume={"decision": decision, "comments": comments}), cfg
        )
    _print_result(ctx, out)


def _print_stats(state: dict[str, Any]) -> None:
    print(
        f"  batches {state.get('batches_done', 0)} · "
        f"dispatches {state.get('dispatches', 0)} · "
        f"stalls {state.get('stalls_total', 0)} · "
        f"restarts {state.get('restarts', 0)}"
    )


def _print_gate(ctx: LoopContext, payload: Any) -> None:
    if not isinstance(payload, dict):
        print(f"\n[parked] {ctx.feature.name}: {payload}")
        return
    gate = payload.get("gate")
    if gate == "completion":
        summary = payload.get("summary", {})
        print(f"\n[completion gate] {ctx.feature.name} — {ctx.feature.title}")
        print(
            f"  reviewer: {summary.get('verdict', '?')} · "
            f"batches {summary.get('batches', 0)} · "
            f"dispatches {summary.get('dispatches', 0)} · "
            f"stalls {summary.get('stalls', 0)} · "
            f"restarts {summary.get('restarts', 0)}"
        )
        print("  approve → buildwright harness approve [comments]")
        print('  reject  → buildwright harness reject "what to change"')
        print('  fix     → buildwright harness fix "what to change"  (back to the implementer)')
    elif gate == "spec":
        print(f"\n[spec gate] {ctx.feature.name} — {ctx.feature.title}")
        print(f"  spec trio at harness/specs/{ctx.feature.name}/ (read it yourself)")
        print("  approve → buildwright harness approve [comments]")
        runlog.emit(
            f"run: {ctx.feature.name} parked at spec gate — review the trio, then approve/reject",
            ctx.project.root,
        )
        print('  reject  → buildwright harness reject "what to change in the spec"')
        print('  fix     → buildwright harness fix "what to change"  (= reject + re-author)')
    elif gate == "parked":
        print(f"\n[parked] {ctx.feature.name} is blocked")
        print(f"  reason: {payload.get('reason', '?')}")
        print("  approve → buildwright harness approve   (resumes the loop)")
        print("  reject  → buildwright harness reject    (leaves it blocked)")
        print(
            "  fix     → buildwright harness fix [comments]  "
            "(comments go to the implementer; caps reset)"
        )
        runlog.emit(
            f"run: {ctx.feature.name} parked — {payload.get('reason', '?')}",
            ctx.project.root,
        )
    else:
        print(f"\n[parked] unknown gate {gate!r}")


def _print_result(ctx: LoopContext, out: dict[str, Any]) -> None:
    parked = out.get("__interrupt__")
    state = {k: v for k, v in out.items() if k != "__interrupt__"}
    log = state.get("log") or []
    if log:
        print("\n--- loop log ---")
        for line in log:
            print(f"  {line}")
    if parked:
        _print_gate(ctx, parked[0].value)
    elif state.get("finalized"):
        print(f"\n[done] {ctx.feature.name} — merged to main, APPROVAL written, status done")
        print(f"  {retro_line(state)}")
        runlog.emit(f"run: {ctx.feature.name} done — merged to main", ctx.project.root)
    else:
        print("\n[stopped] run limit reached — re-run `buildwright harness run` to continue")
        runlog.emit("run: stopped — run limit reached", ctx.project.root)
        _print_stats(state)


def _print_report(report: dict[str, Any]) -> None:
    """The economics table: one row per role, then the feature's totals."""
    print(f"{'feature':<24} {'role':<10} {'model':<24} {'in':>8} {'out':>8} {'$':>10} {'gate':>5}")
    for feat in report["features"]:
        for r in feat["roles"]:
            cost = f"{r['cost']:.4f}" if r["cost"] is not None else "?"
            gate = feat["gate"] or "?"
            print(
                f"{feat['feature']:<24} {r['role']:<10} {r['model']:<24} "
                f"{r['tokens_in']:>8} {r['tokens_out']:>8} {cost:>10} {gate:>5}"
            )
        t = feat["totals"]
        tc = f"{t['cost']:.4f}" if t["cost"] is not None else "?"
        print(
            f"{'  total ' + feat['feature']:<24} {'':<10} {'':<24} "
            f"{t['tokens_in']:>8} {t['tokens_out']:>8} {tc:>10} "
            f"{feat['gate'] or '?':>5}"
        )


def _write_artifact(json_path: str, run_id: str, report: dict[str, Any]) -> None:
    """Receipt header: what produced these numbers, from where, with which price
    table — a number without provenance is worse than a gap (spec §4)."""
    import socket

    from . import __version__ as _bw_version

    artifact = {
        "tool": f"buildwright {_bw_version}",
        "run_id": run_id,
        "generated_at": datetime.now(UTC).isoformat(),
        "host": socket.gethostname(),
        "price_source": "litellm.cost_per_token",
        "report": report,
    }
    p = Path(json_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(artifact, indent=1, ensure_ascii=False))
    print(f"artifact: {p}")


def cmd_economics(
    settings: Settings, run_id: str, feature: str | None, json_path: str | None
) -> int:
    """`economics`: traces → aggregate → table + artifact. Langfuse keys absent → 65
    (nothing to read, never a fake report)."""
    tracer = get_tracer(settings)
    client = getattr(tracer, "_client", None)
    if client is None:
        print(
            "economics: Langfuse is not configured (keys absent) — nothing to read", file=sys.stderr
        )
        return 65
    traces = _fetch_traces(client, run_id)
    if feature:
        traces = [t for t in traces if t["feature"] == feature]
    if not traces:
        print("economics: no observations for this run", file=sys.stderr)
        return 1
    for t in traces:
        t["cost"] = _price(t["model"], t["tokens_in"], t["tokens_out"])
    episodes = _read_gates(settings.debrief_root) if settings.debrief_root else []
    report = _aggregate(traces, episodes)

    _print_report(report)
    if json_path:
        _write_artifact(json_path, run_id, report)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """The CLI surface: one parser per subcommand, with its help text."""
    parser = argparse.ArgumentParser(
        prog="buildwright",
        description="Per-agent model routing: one model per role, local and remote in the same registry.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models", help="list the models in the registry")
    roles_p = sub.add_parser(
        "roles",
        help="show the role -> model mapping; apply debrief proposals or set one directly",
    )
    roles_sub = roles_p.add_subparsers(dest="roles_cmd")
    roles_apply = roles_sub.add_parser(
        "apply",
        help="apply debrief's routing.propose output to .env (the human gate)",
    )
    roles_apply.add_argument(
        "path", nargs="?", default=None, help="proposal file ('-' or omitted = stdin)"
    )
    roles_apply.add_argument("--yes", action="store_true", help=_YES_HELP)
    roles_set = roles_sub.add_parser(
        "set", help="set one role directly: ROLE=model-id (BW_ROLE_ prefix tolerated)"
    )
    roles_set.add_argument("assignment", help="e.g. worker=remote/zai-glm-flash")
    roles_set.add_argument("--yes", action="store_true", help=_YES_HELP)
    ask = sub.add_parser("ask", help="run the plan -> execute -> review pipeline")
    ask.add_argument("task")

    econ = sub.add_parser(
        "economics",
        help="cost/tokens/gates per feature and role, from Langfuse traces",
    )
    econ.add_argument("--run", required=True, help="Langfuse run (trace) id")
    econ.add_argument("--feature", default=None, help="limit the report to one feature slug")
    econ.add_argument(
        "--json",
        dest="json_path",
        nargs="?",
        const="",
        default=None,
        help="write the artifact JSON (to PATH, or to the central "
        "debrief tree when PATH is omitted)",
    )

    harness = sub.add_parser(
        "harness",
        help="inspect/execute a harness-initialized project",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Spec-driven feature loop. run: the spec trio is authored and parked at\n"
            "the spec gate (you review it); approved, it implements batch by batch\n"
            "with hard gates (init.sh, traceability, audit), a reviewer verdict and\n"
            "the adversarial gauntlet, ending at a completion gate you approve\n"
            "(merge to main + APPROVAL + status done).\n\n"
            "Parked gates are resumed with:\n"
            "  approve  continue — optional comments steer the implementer\n"
            "  fix      order a fix — comments (or the parked findings) are\n"
            "           dispatched to the implementer; cycle caps reset\n"
            "  reject   abort — leaves the feature blocked (at the spec gate:\n"
            "           re-author with your comments)"
        ),
    )
    harness_sub = harness.add_subparsers(dest="hcmd", required=True)
    status = harness_sub.add_parser(
        "status", help="feature board + planned role -> model routing (read-only)"
    )
    status.add_argument("path", nargs="?", default=None, help=_PATH_HELP)
    run = harness_sub.add_parser(
        "run", help="run the feature queue: spec gate -> batches -> gates -> human gate"
    )
    run.add_argument(
        "--feature", default=None, help="feature name (default: first in_progress/pending)"
    )
    run.add_argument("--max-tasks", type=int, default=3, help="batch size cap (1-4)")
    run.add_argument("--max-batches", type=int, default=10, help="batch budget for this invocation")
    run.add_argument(
        "--features",
        type=int,
        default=1,
        help="how many features to process in this invocation (default 1)",
    )
    run.add_argument("--yes", action="store_true", help=_YES_HELP)
    run.add_argument(
        "--auto",
        action="store_true",
        help=(
            "run unattended: auto-approve spec and completion gates, cover all "
            "runnable features; stop only at parks (errors the models cannot fix)"
        ),
    )
    run.add_argument("path", nargs="?", default=None, help=_PATH_HELP)

    slice = harness_sub.add_parser(
        "slice",
        help="slice the concept into a proposed feature list (planner role)",
    )
    slice.add_argument(
        "--apply",
        action="store_true",
        help="merge the proposal into harness/feature_list.json",
    )
    slice.add_argument("--path", default=None, help=_PATH_HELP)

    approve = harness_sub.add_parser(
        "approve",
        help="resume a parked gate — optional comments steer the implementer",
    )
    approve.add_argument(
        "comments",
        nargs="*",
        help="steering note, passed to the implementer; recorded in APPROVAL",
    )
    approve.add_argument("--feature", default=None, help=_FEATURE_HELP)
    approve.add_argument("--path", default=None, help=_PATH_HELP)

    reject = harness_sub.add_parser(
        "reject",
        help="abort — leaves the feature blocked (spec gate: re-author with comments)",
    )
    reject.add_argument("comments", nargs="+", help="what to change (fed back to the implementer)")
    reject.add_argument("--feature", default=None, help=_FEATURE_HELP)
    reject.add_argument("--path", default=None, help=_PATH_HELP)

    fix = harness_sub.add_parser(
        "fix",
        help=(
            "resume a parked gate ordering a fix — comments go to the implementer; "
            "no comments = fix the parked findings"
        ),
    )
    fix.add_argument(
        "comments",
        nargs="*",
        help="what to fix (default: the findings the park is about)",
    )
    fix.add_argument("--feature", default=None, help=_FEATURE_HELP)
    fix.add_argument("--path", default=None, help=_PATH_HELP)
    return parser


def _dispatch_roles(args: argparse.Namespace, settings: Settings) -> None:
    if args.roles_cmd == "apply":
        cmd_roles_apply(settings, args.path, args.yes)
    elif args.roles_cmd == "set":
        cmd_roles_set(settings, args.assignment, args.yes)
    else:
        cmd_roles(settings)


def _dispatch_harness(args: argparse.Namespace, settings: Settings) -> None:
    if args.hcmd == "status":
        cmd_harness_status(settings, args.path)
    elif args.hcmd == "run":
        cmd_harness_run(
            settings,
            args.feature,
            args.max_tasks,
            args.max_batches,
            args.features,
            args.path,
            args.yes,
            auto=args.auto,
        )
    elif args.hcmd == "slice":
        cmd_harness_slice(settings, args.path, args.apply)
    else:  # approve | fix | reject — the subcommand name IS the gate decision
        cmd_harness_gate(
            settings,
            args.hcmd,
            " ".join(args.comments),
            args.feature,
            args.path,
        )


def _dispatch(args: argparse.Namespace, settings: Settings) -> None:
    if args.cmd == "models":
        cmd_models(settings)
    elif args.cmd == "roles":
        _dispatch_roles(args, settings)
    elif args.cmd == "harness":
        _dispatch_harness(args, settings)
    else:
        cmd_ask(settings, args.task)


def main(argv: list[str] | None = None) -> None:
    args = _build_parser().parse_args(argv)
    settings = Settings()
    if args.cmd == "economics":
        json_target = args.json_path
        if json_target == "":
            base = settings.debrief_root or (Path.cwd() / "artifacts")
            json_target = str(base / "economics" / f"{args.run}.json")
        sys.exit(cmd_economics(settings, args.run, args.feature, json_target))

    try:
        _dispatch(args, settings)
    except (KeyError, RuntimeError, FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

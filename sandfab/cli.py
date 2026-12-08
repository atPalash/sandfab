"""sandfab command line: run and inspect pipelines in the terminal.

    sandfab <pipeline> run [-y] [--from-stage STAGE]
    sandfab <pipeline> status                show persisted run status
    sandfab <pipeline> attach                reattach to a running pipeline
    sandfab <pipeline> cancel                cancel a running pipeline
    sandfab <pipeline> duplicate <new-name>  duplicate a definition
    sandfab list                             list available pipeline files

A pipeline `name` resolves to <work>/definitions/<name>.yml, else to a bundled
example. Re-running a pipeline whose on-disk tree already exists prompts before
clearing it (skip the prompt with -y). `--from-stage STAGE` starts at STAGE and
reuses the earlier stages' output from a prior run (clearing only STAGE onward),
so a later stage can run again without rerunning the ones before it. Interactive
runs use tmux; press Ctrl-A then d to detach the whole pipeline, and use
`<pipeline> status` or `<pipeline> attach` afterward. The engine runs
in-process inside that tmux session; there is no server or browser.
"""

import argparse
import asyncio
import json
import os
import shutil
import shlex
import subprocess
import sys
import time
from pathlib import Path

import yaml

from sandfab import config, registry, runner, tui
from sandfab.models import PipelineDefError, is_safe_name, load_pipeline_yaml
from sandfab.states import PipelineStatus

_EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _resolve_target(target: str) -> Path | None:
    """Resolve a run target to a .yml path, or None if not found."""
    direct = Path(target)
    if direct.is_file():
        return direct
    for base in (config.DEFINITIONS_ROOT, _EXAMPLES):
        candidate = base / f"{target}.yml"
        if candidate.is_file():
            return candidate
    return None


def _available() -> list[Path]:
    found: list[Path] = []
    if config.DEFINITIONS_ROOT.is_dir():
        found.extend(sorted(config.DEFINITIONS_ROOT.glob("*.yml")))
    return found


def _clear_disk(name: str) -> None:
    for root in (config.PIPELINE_ROOT, config.CONTROL_ROOT):
        target = root / name
        safe = config.assert_contained(target, target)
        if safe.exists():
            shutil.rmtree(safe)


def _clear_disk_from_stage(name: str, stages: list[str], start_index: int) -> None:
    """Clear only the stage trees from start_index onward, keeping earlier ones."""
    for stage_name in stages[start_index:]:
        for root in (config.PIPELINE_ROOT, config.CONTROL_ROOT):
            target = root / name / stage_name
            safe = config.assert_contained(target, target)
            if safe.exists():
                shutil.rmtree(safe)


def _backup_disk(name: str) -> Path:
    """Copy the complete prior run tree and control data before cleanup."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = config.WORK_ROOT / "backups" / name / stamp
    config.assert_contained(backup, backup)
    backup.mkdir(parents=True, exist_ok=False)
    for label, root in (("pipeline", config.PIPELINE_ROOT),
                        ("control", config.CONTROL_ROOT)):
        source = root / name
        if source.exists():
            shutil.copytree(source, backup / label)
    return backup


def _confirm_clear(name: str, message: str) -> bool:
    reply = input(f"{message} [y]es/[b]ackup/[N]o? ").strip().lower()
    if reply in ("y", "yes"):
        return True
    if reply in ("b", "backup"):
        backup = _backup_disk(name)
        print(f"backup created: {backup}")
        return True
    print("aborted.")
    return False


def _session_name(name: str) -> str:
    return f"sandfab-{name}"


def _session_exists(session: str) -> bool:
    """Check one exact tmux session, not a prefix/window target."""
    return subprocess.run(
        ["tmux", "has-session", "-t", f"={session}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0


def _status_path(name: str) -> Path:
    return config.RUNS_ROOT / f"{name}.json"


def _write_status(name: str, status: str, session: str | None = None,
                  run: runner.RunState | None = None,
                  stages: list | None = None) -> None:
    config.RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    path = _status_path(name)
    tmp = path.with_suffix(".tmp")
    data = {
        "name": name,
        "status": status,
        "session": session or _session_name(name),
        "updated": time.time(),
    }
    if run is not None:
        stages = [
            {
                "name": stage.name,
                "status": stage.status.value,
                "jobs": [
                    {
                        "name": job.name,
                        "status": job.status.value,
                        "reused": job.reused,
                    }
                    for job in stage.jobs
                ],
            }
            for stage in run.stages
        ]
    if stages is not None:
        data["stages"] = stages
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_status(name: str) -> dict | None:
    try:
        return json.loads(_status_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _reconcile_status(name: str, data: dict) -> dict:
    """Mark a persisted run orphaned when its tmux session disappeared."""
    if (
        data.get("status") == PipelineStatus.RUNNING.value
        and data.get("session") != "web"
        and shutil.which("tmux") is not None
        and not _session_exists(data.get("session", _session_name(name)))
    ):
        _write_status(name, PipelineStatus.ORPHANED.value,
                      data.get("session", _session_name(name)),
                      stages=data.get("stages"))
        data = {**data, "status": PipelineStatus.ORPHANED.value}
    return data


def _print_status_tree(data: dict) -> None:
    print(f"{data['name']}\t{data['status']}")
    for stage in data.get("stages", []):
        print(f"  {stage['name']}\t{stage['status']}")
        for job in stage.get("jobs", []):
            print(f"    {job['name']}\t{job['status']}")
            if job["status"] == "FAILED":
                log = (
                    config.CONTROL_ROOT
                    / data["name"]
                    / stage["name"]
                    / job["name"]
                    / "console.log"
                )
                print(f"      log: {log}")
                try:
                    with log.open("rb") as stream:
                        stream.seek(0, os.SEEK_END)
                        size = stream.tell()
                        stream.seek(max(0, size - 8192))
                        lines = stream.read().decode(
                            "utf-8", errors="replace"
                        ).splitlines()[-2:]
                    for line in lines:
                        print(f"        {line}")
                except OSError as exc:
                    print(f"        unable to read log: {exc}")


async def _run_with_status(run: runner.RunState, start_index: int,
                           wait_for_quit: bool, name: str) -> int:
    pipeline = asyncio.create_task(
        tui.run_pipeline(
            run, start_index=start_index, wait_for_quit=wait_for_quit
        )
    )
    while not pipeline.done():
        _write_status(name, run.status.value, run=run)
        await asyncio.sleep(0.15)
    result = await pipeline
    _write_status(name, run.status.value, run=run)
    return result


def _start_tmux(target: str, assume_yes: bool, from_stage: str | None,
                name: str) -> int:
    if shutil.which("tmux") is None:
        print("error: tmux is required for interactive runs and detach support",
              file=sys.stderr)
        return 2
    session = _session_name(name)
    if _session_exists(session):
        print(f"error: pipeline '{name}' is already running; attach with "
              f"'sandfab {name} attach'", file=sys.stderr)
        return 2

    args = [sys.executable, "-m", "sandfab.cli", target, "run", "--_worker"]
    if assume_yes:
        args.append("--yes")
    if from_stage is not None:
        args.extend(["--from-stage", from_stage])
    command = " ".join(shlex.quote(arg) for arg in args)
    created = subprocess.run(
        ["tmux", "new-session", "-d", "-s", session, command],
        capture_output=True, text=True,
    )
    if created.returncode != 0:
        print(f"error: could not start detached run: {created.stderr.strip()}",
              file=sys.stderr)
        return 2
    subprocess.run(["tmux", "set-option", "-t", session, "prefix", "C-a"],
                   check=True)
    subprocess.run(["tmux", "bind-key", "-T", "prefix", "d", "detach-client"],
                   check=True)
    os.execvp("tmux", ["tmux", "attach-session", "-t", session])
    return 2


def cmd_cancel(name: str) -> int:
    if shutil.which("tmux") is None:
        print("error: tmux is required for cancel", file=sys.stderr)
        return 2
    session = _session_name(name)
    if not _session_exists(session):
        print(f"error: no active run for '{name}'", file=sys.stderr)
        return 2
    killed = subprocess.run(
        ["tmux", "kill-session", "-t", session],
        capture_output=True, text=True,
    )
    if killed.returncode != 0:
        print(f"error: could not cancel '{name}': {killed.stderr.strip()}",
              file=sys.stderr)
        return 2
    previous = _read_status(name)
    _write_status(
        name,
        PipelineStatus.CANCELLED.value,
        session,
        stages=previous.get("stages") if previous else None,
    )
    print(f"{name}: CANCELLED")
    return 0


def cmd_run(target: str, assume_yes: bool, from_stage: str | None = None,
            worker: bool = False) -> int:
    path = _resolve_target(target)
    if path is None:
        print(f"error: no pipeline '{target}' (not a file, definition, or example)",
              file=sys.stderr)
        return 2
    try:
        definition = load_pipeline_yaml(path)
    except PipelineDefError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    name = definition.name
    if not worker and sys.stdin.isatty() and sys.stdout.isatty():
        return _start_tmux(target, assume_yes, from_stage, name)
    tree = config.PIPELINE_ROOT / name

    # --from-stage: start at the named stage, keeping earlier stages' output so
    # later stages can still read it; clear only this stage onward.
    start_index = 0
    if from_stage is not None:
        if from_stage not in definition.stages:
            print(f"error: stage '{from_stage}' is not in pipeline '{name}' "
                  f"(stages: {', '.join(definition.stages)})", file=sys.stderr)
            return 2
        start_index = definition.stages.index(from_stage)

    if start_index > 0:
        # Earlier stages must have succeeded before, or there is nothing to reuse.
        unusable = runner.unusable_prior_stages(name, definition.stages[:start_index])
        if unusable:
            print(f"error: cannot start at '{from_stage}': earlier stage(s) "
                  f"{', '.join(unusable)} did not succeed or have no prior "
                  f"output. run the full pipeline first.", file=sys.stderr)
            return 2
        if not assume_yes:
            if not _confirm_clear(
                name,
                f"this will clear stages from '{from_stage}' onward of '{name}' "
                f"(keeping earlier stages). proceed?",
            ):
                return 1
        _clear_disk_from_stage(name, definition.stages, start_index)
    else:
        # Full run: clear a prior on-disk tree (FR-21); confirm unless -y.
        if tree.exists():
            if not assume_yes:
                if not _confirm_clear(
                    name,
                    f"this will clear the previous run of '{name}'. proceed?",
                ):
                    return 1
            _clear_disk(name)

    registry.register_definition(definition)
    run = runner.build_run(definition)
    _write_status(name, "RUNNING", run=run)
    if start_index > 0:
        runner.mark_prior_stages_complete(run, start_index)
    result = asyncio.run(
        _run_with_status(run, start_index, not worker, name)
    )
    return result


def cmd_list() -> int:
    files = _available()
    if not files:
        print("no pipelines found (add a *.yml under "
              f"{config.DEFINITIONS_ROOT} or use a bundled example)")
        return 0
    for path in files:
        print(path.stem + "\t" + str(path))
    return 0


def cmd_status(name: str | None = None) -> int:
    paths = [_status_path(name)] if name else sorted(config.RUNS_ROOT.glob("*.json"))
    if not paths:
        print("no runs found")
        return 0
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        data = _reconcile_status(data["name"], data)
        _print_status_tree(data)
    return 0


def cmd_attach(name: str) -> int:
    if shutil.which("tmux") is None:
        print("error: tmux is required for attach", file=sys.stderr)
        return 2
    session = _session_name(name)
    if not _session_exists(session):
        data = _read_status(name)
        if data and data.get("status") == PipelineStatus.RUNNING.value:
            _reconcile_status(name, data)
            print(
                f"error: run for '{name}' is no longer active "
                "(its tmux session is gone); status is now ORPHANED",
                file=sys.stderr,
            )
            return 2
        print(f"error: no active run for '{name}'", file=sys.stderr)
        return 2
    os.execvp("tmux", ["tmux", "attach-session", "-t", session])
    return 2


def cmd_duplicate(source: str, new_name: str) -> int:
    source_path = _resolve_target(source)
    if source_path is None:
        print(f"error: no pipeline '{source}' (not a file, definition, or example)",
              file=sys.stderr)
        return 2
    if not is_safe_name(new_name):
        print(f"error: invalid pipeline name '{new_name}'", file=sys.stderr)
        return 2

    try:
        definition = load_pipeline_yaml(source_path)
    except PipelineDefError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    destination = config.DEFINITIONS_ROOT / f"{new_name}.yml"
    try:
        config.assert_contained(destination, destination)
    except config.PathSafetyError as exc:
        print(f"error: unsafe destination for '{new_name}': {exc}", file=sys.stderr)
        return 2
    if destination.exists():
        print(f"error: pipeline definition '{new_name}' already exists",
              file=sys.stderr)
        return 2

    config.DEFINITIONS_ROOT.mkdir(parents=True, exist_ok=True)
    data = definition.dict()
    data["name"] = new_name
    destination.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    print(f"duplicated {definition.name} -> {new_name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sandfab",
        usage="sandfab <pipeline> {run,status,attach,cancel,duplicate} [options]\n"
              "       sandfab list [-h]",
        description="Run and inspect pipelines in the terminal.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser(
        "run", prog="sandfab <pipeline> run",
        help="run a pipeline and watch it live",
    )
    run_p.add_argument("target", help="a pipeline.yml path, a definition name, or an example name")
    run_p.add_argument("-y", "--yes", action="store_true",
                       help="clear a previous run without prompting")
    run_p.add_argument("--from-stage", metavar="STAGE", default=None,
                       help="start at STAGE, reusing earlier stages' prior output "
                            "(clears only STAGE onward)")
    run_p.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)

    sub.add_parser("list", prog="sandfab list", help="list available pipeline files")
    status_p = sub.add_parser(
        "status", prog="sandfab <pipeline> status",
        help="show pipeline run status",
    )
    status_p.add_argument("name")
    attach_p = sub.add_parser(
        "attach", prog="sandfab <pipeline> attach",
        help="reattach to a running pipeline",
    )
    attach_p.add_argument("name")
    cancel_p = sub.add_parser(
        "cancel", prog="sandfab <pipeline> cancel",
        help="cancel a running pipeline",
    )
    cancel_p.add_argument("name")
    duplicate_p = sub.add_parser(
        "duplicate", prog="sandfab <pipeline> duplicate",
        help="duplicate a pipeline definition",
    )
    duplicate_p.add_argument("source")
    duplicate_p.add_argument("new_name")
    return parser


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    commands = {"run", "status", "attach", "cancel", "duplicate"}
    if argv and argv[0] in commands:
        print(
            "error: use 'sandfab <pipeline> "
            f"{argv[0]}' (pipeline name comes first)",
            file=sys.stderr,
        )
        return 2
    # Normalize the pipeline-first grammar for argparse subcommands.
    if len(argv) >= 2 and argv[1] in commands:
        pipeline, command, *rest = argv
        argv = [command, pipeline, *rest]

    args = build_parser().parse_args(argv)
    if args.command == "run":
        return cmd_run(args.target, args.yes, args.from_stage, args._worker)
    if args.command == "list":
        return cmd_list()
    if args.command == "status":
        return cmd_status(args.name)
    if args.command == "attach":
        return cmd_attach(args.name)
    if args.command == "cancel":
        return cmd_cancel(args.name)
    if args.command == "duplicate":
        return cmd_duplicate(args.source, args.new_name)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""sandfab command line: run and inspect pipelines in the terminal.

    sandfab run <pipeline.yml | name> [-y] [--from-stage STAGE]
    sandfab list                             list available pipeline files

A pipeline `name` resolves to <work>/definitions/<name>.yml, else to a bundled
example. Re-running a pipeline whose on-disk tree already exists prompts before
clearing it (skip the prompt with -y). `--from-stage STAGE` starts at STAGE and
reuses the earlier stages' output from a prior run (clearing only STAGE onward),
so a later stage can run again without rerunning the ones before it. The engine
runs in-process; there is no server or browser.
"""

import argparse
import asyncio
import shutil
import sys
from pathlib import Path

from sandfab import config, registry, runner, tui
from sandfab.models import PipelineDefError, load_pipeline_yaml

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
    for base in (config.DEFINITIONS_ROOT, _EXAMPLES):
        if base.is_dir():
            found.extend(sorted(base.glob("*.yml")))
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


def cmd_run(target: str, assume_yes: bool, from_stage: str | None = None) -> int:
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
        # Earlier stages must have run before, or there is nothing to read.
        missing = [s for s in definition.stages[:start_index]
                   if not (tree / s).exists()]
        if missing:
            print(f"error: cannot start at '{from_stage}': earlier stage(s) "
                  f"{', '.join(missing)} have no prior output. run the full "
                  f"pipeline first.", file=sys.stderr)
            return 2
        if not assume_yes:
            reply = input(
                f"this will clear stages from '{from_stage}' onward of '{name}' "
                f"(keeping earlier stages). proceed? [y/N] "
            ).strip().lower()
            if reply not in ("y", "yes"):
                print("aborted.")
                return 1
        _clear_disk_from_stage(name, definition.stages, start_index)
    else:
        # Full run: clear a prior on-disk tree (FR-21); confirm unless -y.
        if tree.exists():
            if not assume_yes:
                reply = input(
                    f"this will clear the previous run of '{name}'. proceed? [y/N] "
                ).strip().lower()
                if reply not in ("y", "yes"):
                    print("aborted.")
                    return 1
            _clear_disk(name)

    registry.register_definition(definition)
    run = runner.build_run(definition)
    if start_index > 0:
        runner.mark_prior_stages_complete(run, start_index)
    return asyncio.run(tui.run_pipeline(run, start_index=start_index))


def cmd_list() -> int:
    files = _available()
    if not files:
        print("no pipelines found (add a *.yml under "
              f"{config.DEFINITIONS_ROOT} or use a bundled example)")
        return 0
    for path in files:
        print(path.stem + "\t" + str(path))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandfab")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="run a pipeline and watch it live")
    run_p.add_argument("target", help="a pipeline.yml path, a definition name, or an example name")
    run_p.add_argument("-y", "--yes", action="store_true",
                       help="clear a previous run without prompting")
    run_p.add_argument("--from-stage", metavar="STAGE", default=None,
                       help="start at STAGE, reusing earlier stages' prior output "
                            "(clears only STAGE onward)")

    sub.add_parser("list", help="list available pipeline files")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return cmd_run(args.target, args.yes, args.from_stage)
    if args.command == "list":
        return cmd_list()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

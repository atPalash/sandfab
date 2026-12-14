"""Paths and cleanup for pipeline output and job control files."""

import logging
import shutil
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from sandfab import config


def job_dir(name: str, stage: str, job: str) -> Path:
    return config.PIPELINE_ROOT / name / stage / job


def log_path(name: str, stage: str, job: str) -> Path:
    return config.CONTROL_ROOT / name / stage / job / "console.log"


def has_output(name: str) -> bool:
    return (config.PIPELINE_ROOT / name).is_dir()


def _targets(name: str, stages: list[str] | None):
    """Locate only this run’s directories, preserving shared metadata."""
    targets = []
    for root in (config.PIPELINE_ROOT, config.CONTROL_ROOT):
        base = root / name
        config.assert_contained(base, base)
        if base.is_symlink():
            raise config.PathSafetyError(f"refusing to clear linked workspace {base}")
        if stages is not None:
            targets.extend(base / stage for stage in stages)
        elif root == config.CONTROL_ROOT and name in {"runs", "schedules"}:
            # Pipeline names can coincide with the directories holding JSON metadata.
            if base.is_dir():
                targets.extend(child for child in base.iterdir() if child.is_dir())
        else:
            targets.append(base)
    for target in targets:
        if target.is_symlink():
            raise config.PathSafetyError(f"refusing to clear linked workspace {target}")
        if target.is_dir():
            yield target


def clear(name: str) -> None:
    for target in list(_targets(name, None)):
        shutil.rmtree(target)


@contextmanager
def prepare_run(name: str, stages: list[str] | None, metadata: list[Path]):
    """Undo a failed start without copying logs or job output.

    Metadata writers use atomic replacement, so hard links retain the old
    versions. All paths share the work volume. No awaits during this swap.
    """
    targets = list(_targets(name, stages))
    config.WORK_ROOT.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix=".start-", dir=config.WORK_ROOT))
    rollback = ExitStack()
    try:
        for i, path in enumerate(metadata):
            if path.exists():
                saved = backup / f"file-{i}"
                saved.hardlink_to(path)
                rollback.callback(saved.replace, path)
            else:
                rollback.callback(path.unlink, missing_ok=True)
        for i, target in enumerate(targets):
            saved = target.rename(backup / f"tree-{i}")
            rollback.callback(saved.rename, target)
        yield
    except BaseException:
        # Keep the backup for recovery if restoration itself fails.
        rollback.close()
        shutil.rmtree(backup, ignore_errors=True)
        raise
    else:
        rollback.pop_all()
        try:
            shutil.rmtree(backup)
        except OSError:
            logging.getLogger(__name__).exception("Cleanup failed for %s", backup)

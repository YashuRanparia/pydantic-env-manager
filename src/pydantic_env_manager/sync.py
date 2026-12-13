"""Public API: sync_env, check_env and the EnvManagedSettings boot hook."""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Callable, ClassVar, Dict, List, NamedTuple, Optional, Sequence, Tuple, Type, Union

from pydantic_settings import BaseSettings

from . import envfile
from .render import render_example
from .schema import VarSpec, collect

log = logging.getLogger(__name__)
PathLike = Union[str, "os.PathLike[str]"]


class SyncResult(NamedTuple):
    example_changed: bool  # any hard file changed
    env_changed: bool  # any soft file changed
    files: Dict[Path, bool]  # every listed file -> whether it was written
    errors: Dict[Path, str]  # files that could not be handled (also logged)


class CheckReport(NamedTuple):
    problems: List[str]  # fail the check
    notes: List[str]  # informational only
    missing: List[str]  # env keys declared in Settings but absent from soft files
    errors: Dict[Path, str]  # unreachable files (also logged)


def _paths(value: Any) -> List[Path]:
    if value is None:
        return []
    if isinstance(value, (str, os.PathLike)):
        return [Path(value)]
    return [Path(v) for v in value]


def _unique(paths: List[Path]) -> List[Path]:
    seen: Dict[Path, Path] = {}
    for p in paths:
        seen.setdefault(p.resolve(), p)
    return list(seen.values())


def _resolve(
    cls: Type[BaseSettings],
    env_file: Optional[PathLike],
    example_file: Optional[PathLike],
    hard: Any,
    soft: Any,
) -> Tuple[List[Path], List[Path]]:
    """Return (hard, soft) paths. Defaults: soft = the class's env_file entries else .env,
    hard = .env.example next to the first soft file."""
    soft_l = _paths(soft) + _paths(env_file)
    if not soft_l:
        cfg = cls.model_config.get("env_file")
        entries = list(cfg) if isinstance(cfg, (list, tuple)) else [cfg]
        soft_l = [Path(e) for e in entries if e] or [Path(".env")]
    hard_l = _paths(hard) + _paths(example_file) or [soft_l[0].with_name(".env.example")]
    hard_l, soft_l = _unique(hard_l), _unique(soft_l)
    clash = {p.resolve() for p in hard_l} & {p.resolve() for p in soft_l}
    if clash:
        raise ValueError(f"listed as both hard and soft: {', '.join(sorted(map(str, clash)))}")
    return hard_l, soft_l


def _problem(path: Path) -> Optional[str]:
    if path.is_dir():
        return "is a directory"
    if not path.parent.is_dir():
        return f"parent directory {path.parent} does not exist"
    return None


def _guard(path: Path, role: str, errors: Dict[Path, str], fn: Callable[[], Any]) -> Any:
    """Run `fn` for one file; an unreachable file is logged and recorded, never raised."""
    try:
        msg = _problem(path)
        if msg:
            raise OSError(msg)
        return fn()
    except (OSError, UnicodeError) as exc:
        errors[path] = str(exc)
        log.warning("pydantic-env-manager: %s (%s): %s; skipped", path, role, exc)
        return None


def _read(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def _write(path: Path, text: str, private: bool) -> bool:
    """Atomically write `text`; returns False (and touches nothing) if unchanged."""
    if _read(path) == text:
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        elif not private:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    return True


def _example_text(cls: Type[BaseSettings], specs: List[VarSpec], example: Path) -> str:
    old = _read(example) or ""
    eol = "\r\n" if "\r\n" in old else "\n"
    return render_example(specs, f"{cls.__module__}.{cls.__qualname__}", eol)


def sync_env(
    cls: Type[BaseSettings],
    env_file: Optional[PathLike] = None,
    example_file: Optional[PathLike] = None,
    *,
    hard: Optional[Sequence[PathLike]] = None,
    soft: Optional[Sequence[PathLike]] = None,
) -> SyncResult:
    """Hard-sync `hard` files (regenerated templates) and soft-sync `soft` files (merge-only).

    `env_file` / `example_file` are single-file shorthands for `soft` / `hard`.
    """
    hard_l, soft_l = _resolve(cls, env_file, example_file, hard, soft)
    cs = bool(cls.model_config.get("case_sensitive"))
    specs = collect(cls)
    files: Dict[Path, bool] = {}
    errors: Dict[Path, str] = {}

    def one(path: Path, is_hard: bool) -> bool:
        existed = path.exists()
        if is_hard:
            changed = _write(path, _example_text(cls, specs, path), private=False)
        else:
            changed = _write(path, envfile.merge(_read(path) or "", specs, cs), private=True)
        if changed and not existed:
            log.info("pydantic-env-manager: created %s (%s)", path, "hard" if is_hard else "soft")
        return changed

    for is_hard, paths in ((True, hard_l), (False, soft_l)):
        for path in paths:
            files[path] = bool(_guard(path, "hard" if is_hard else "soft", errors, lambda: one(path, is_hard)))
    return SyncResult(
        any(files[p] for p in hard_l), any(files[p] for p in soft_l), files, errors
    )


def check_env(
    cls: Type[BaseSettings],
    env_file: Optional[PathLike] = None,
    example_file: Optional[PathLike] = None,
    *,
    hard: Optional[Sequence[PathLike]] = None,
    soft: Optional[Sequence[PathLike]] = None,
) -> CheckReport:
    """Report drift without writing anything. A missing soft file is skipped (e.g. in CI)."""
    hard_l, soft_l = _resolve(cls, env_file, example_file, hard, soft)
    cs = bool(cls.model_config.get("case_sensitive"))
    specs = collect(cls)
    problems: List[str] = []
    notes: List[str] = []
    missing: List[str] = []
    errors: Dict[Path, str] = {}

    def check_hard(path: Path) -> None:
        if _read(path) != _example_text(cls, specs, path):
            problems.append(f"{path} is out of date")

    def check_soft(path: Path) -> None:
        text = _read(path)
        if text is None:
            notes.append(f"{path} not found, skipped")
            log.info("pydantic-env-manager: %s (soft) not found, skipped", path)
            return
        absent, extra = envfile.missing_and_extra(text, specs, cs)
        if absent:
            problems.append(f"{path} is missing: {', '.join(absent)}")
            missing.extend(k for k in absent if k not in missing)
        if extra:
            notes.append(f"{path} has keys not in settings: {', '.join(extra)}")

    for path in hard_l:
        _guard(path, "hard", errors, lambda: check_hard(path))
    for path in soft_l:
        _guard(path, "soft", errors, lambda: check_soft(path))
    return CheckReport(problems, notes, missing, errors)


def _skip_boot_sync() -> bool:
    return any(os.environ.get(v, "").lower() not in ("", "0", "false") for v in ("CI", "PROD"))


class EnvManagedSettings(BaseSettings):
    """BaseSettings that syncs .env / .env.example on creation when `env_sync_on_init = True`.

    Dev convenience only: skipped when CI or PROD is set; failures only warn.
    """

    env_sync_on_init: ClassVar[bool] = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if type(self).env_sync_on_init and not _skip_boot_sync():
            try:
                sync_env(type(self))
            except Exception as exc:  # never break the app over a dev convenience
                log.warning("pydantic-env-manager: sync failed: %s", exc)

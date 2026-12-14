"""Runtime asset path resolution supporting both local git checkouts and built wheels (MED-02)."""

from __future__ import annotations

from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _APP_DIR.parent
_BUNDLED_DIR = _APP_DIR / "_bundled"


def resolve_factory_root() -> Path:
    checkout_path = _REPO_ROOT / "factory"
    if checkout_path.is_dir():
        return checkout_path
    bundled_path = _BUNDLED_DIR / "factory"
    if bundled_path.is_dir():
        return bundled_path
    return checkout_path


def resolve_sandbox_cli_path() -> Path:
    checkout_path = _REPO_ROOT / "services" / "pdf-sandbox" / "sandbox_cli.py"
    if checkout_path.is_file():
        return checkout_path
    bundled_path = _BUNDLED_DIR / "sandbox_cli.py"
    if bundled_path.is_file():
        return bundled_path
    return checkout_path


def resolve_default_cases_root() -> Path:
    # Inside a git checkout, keep cases under <repo>/.local_storage/cases;
    # when installed as a wheel inside site-packages, NEVER write into site-packages!
    if (_REPO_ROOT / "pyproject.toml").is_file():
        return _REPO_ROOT / ".local_storage" / "cases"
    return Path.cwd() / ".local_storage" / "cases"

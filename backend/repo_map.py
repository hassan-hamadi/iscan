"""Deterministic repository map: likely authorization anchors as file lists and path:line pointers, no contents."""

import json
from pathlib import Path
import re
from typing import Any, Iterable

from . import checkout

MAX_MAP_PATHS = 40
MAX_COMPOSER_FILES = 5
STACKS = ("django", "laravel")
MAP_NOTE = "Pointers only. Read a file with read_lines before citing it."

DJANGO_POINTER_TERMS = {
    "middleware_settings": ("MIDDLEWARE",),
    "drf_permission_settings": ("REST_FRAMEWORK", "DEFAULT_PERMISSION_CLASSES"),
}
LARAVEL_ANCHORS = {
    "app/Providers/AuthServiceProvider.php",
    "app/Http/Kernel.php",
    "bootstrap/app.php",
}


def _cap(items: Iterable[str]) -> dict[str, Any]:
    values = list(items)
    return {"paths": values[:MAX_MAP_PATHS], "total": len(values)}


def _name(rel: str) -> str:
    return rel.rsplit("/", 1)[-1]


def _ends_with(rel: str, suffix: str) -> bool:
    return rel == suffix or rel.endswith("/" + suffix)


def _contains_dir(rel: str, segment_path: str) -> bool:
    return rel.startswith(segment_path + "/") or ("/" + segment_path + "/") in rel


def _requires_laravel(root: Path, rel: str) -> bool:
    lines = checkout.read_repo_lines(root / rel)
    if isinstance(lines, str):
        return False
    try:
        data = json.loads("\n".join(lines))
    except ValueError:
        return False
    require = data.get("require") if isinstance(data, dict) else None
    return isinstance(require, dict) and "laravel/framework" in require


def detect_stack(root: Path, allowed_files: list[str]) -> str | None:
    if any(_name(rel) == "manage.py" for rel in allowed_files):
        return "django"
    if any(_name(rel) == "artisan" for rel in allowed_files):
        return "laravel"
    composer = [rel for rel in allowed_files if _name(rel) == "composer.json"]
    if any(_requires_laravel(root, rel) for rel in composer[:MAX_COMPOSER_FILES]):
        return "laravel"
    return None


def _is_django_settings(rel: str) -> bool:
    if not rel.endswith(".py"):
        return False
    name = _name(rel)
    return name == "settings.py" or name.startswith("settings_") or "/settings/" in ("/" + rel)


def _pointers(root: Path, files: list[str], terms: tuple[str, ...]) -> list[str]:
    pattern = re.compile("|".join(re.escape(term) for term in terms))
    found: list[str] = []
    for rel in files:
        lines = checkout.read_repo_lines(root / rel)
        if isinstance(lines, str):
            continue
        found.extend(f"{rel}:{idx}" for idx, line in enumerate(lines, start=1) if pattern.search(line))
    return found


def _django_map(root: Path, files: list[str]) -> dict[str, Any]:
    settings = [rel for rel in files if _is_django_settings(rel)]
    lists = {
        "url_files": _cap(rel for rel in files if _name(rel) == "urls.py"),
        "settings_modules": _cap(settings),
    }
    for key, terms in DJANGO_POINTER_TERMS.items():
        lists[key] = _cap(_pointers(root, settings, terms))
    return lists


def _laravel_map(files: list[str]) -> dict[str, Any]:
    return {
        "route_files": _cap(
            rel for rel in files if rel.endswith(".php") and "/" in rel and rel.rsplit("/", 2)[-2] == "routes"
        ),
        "policies": _cap(rel for rel in files if _contains_dir(rel, "app/Policies")),
        "middleware": _cap(rel for rel in files if _contains_dir(rel, "app/Http/Middleware")),
        "auth_setup": _cap(rel for rel in files if any(_ends_with(rel, anchor) for anchor in LARAVEL_ANCHORS)),
    }


def build_repo_map(root: Path, stack: str | None, allowed_files: list[str]) -> dict[str, Any]:
    """Map likely authorization anchors using only the allowed file set. Each list holds at most 40 entries,
    with its full count in 'total'."""
    chosen = stack.strip().lower() if isinstance(stack, str) and stack.strip().lower() in STACKS else None
    stack_source = "finding_metadata" if chosen else None
    if chosen is None:
        chosen = detect_stack(root, allowed_files)
        stack_source = "detected" if chosen else None
    if chosen == "django":
        lists = _django_map(root, allowed_files)
    elif chosen == "laravel":
        lists = _laravel_map(allowed_files)
    else:
        lists = {}
    # Empty lists are left out to keep the first message short.
    lists = {key: value for key, value in lists.items() if value["total"]}
    return {"stack": chosen, "stack_source": stack_source, "note": MAP_NOTE, "lists": lists}


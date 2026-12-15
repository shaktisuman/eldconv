"""What eldconv knows about a particular source tree (data/<name>.json).

A tree of many projects, FreeRTOS say, has no single build: a recipe lists the projects, the
settings each one needs, what has to be fetched, and the small fixes without which a project
does not build with any current toolchain. The fixes are applied to the converted tree and to
the reference copy alike, never to the source tree, so both linkers see the same sources.
"""
from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from .log import NULL_LOG, Log

DATA = Path(__file__).parent / "data"
NAMES = ("freertos",)


class RecipeError(ValueError):
    pass


def load(name: str) -> dict:
    return json.loads((DATA / f"{name}.json").read_text())


def detect(src: Path) -> Optional[dict]:
    """The recipe whose tree `src` is, or None."""
    for name in NAMES:
        recipe = load(name)
        if all((Path(src) / d).is_dir() for d in recipe["detect"]):
            return recipe
    return None


def _is_git(path: Path) -> bool:
    return (path / ".git").exists()


def missing_setup(recipe: dict, src: Path) -> List[List[str]]:
    """The git commands that would fetch what the recipe's projects still lack in `src`."""
    cmds: List[List[str]] = []
    for step in recipe.get("setup", []):
        repo = Path(src) / step["repo"]
        if "submodules" in step:
            want = [s for s in step["submodules"]
                    if not (repo / s).is_dir() or not any((repo / s).iterdir())]
            if want:
                cmds.append(["git", "-C", str(repo), "submodule", "update", "--init", "--depth", "1", "--", *want])
        elif not (repo / step["has"]).is_file():
            cmds.append(["git", "-C", str(repo), "fetch", "--depth", "1", "origin", "main"])
            cmds.append(["git", "-C", str(repo), "checkout", step["commit"]])
    return cmds


def setup(recipe: dict, src: Path, log: Log = NULL_LOG) -> None:
    """Fetch what is missing. Later steps depend on earlier ones, so it asks again after each."""
    if not _is_git(Path(src)):
        if missing_setup(recipe, src):
            raise RecipeError(f"--setup needs {src} to be a git checkout of {recipe['title']}")
        return
    done: List[List[str]] = []
    while True:
        cmds = [c for c in missing_setup(recipe, src) if c not in done]
        if not cmds:
            return
        cmd = cmds[0]
        log.step(" ".join(cmd))
        try:
            r = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as e:
            raise RecipeError(f"--setup: cannot run git: {e}") from e
        if r.returncode:
            raise RecipeError(f"--setup: `{' '.join(cmd)}` failed: {r.stderr.strip()[-500:]}")
        done.append(cmd)


def apply_fixups(recipe: dict, tree: Path) -> Tuple[List[str], List[str]]:
    """Apply the recipe's fixes under `tree`; returns (changed files, one line per change).

    Safe to repeat. A fix whose file is not there (a submodule left out) is skipped."""
    tree = Path(tree)
    changed: List[str] = []
    notes: List[str] = []
    for fix in recipe.get("fixups", []):
        rel = fix.get("file") or fix.get("to") or fix.get("link")
        path = tree / rel
        if "file" in fix:
            if not path.is_file():
                continue
            data = path.read_bytes()
            old, new = fix["old"].encode(), fix["new"].encode()
            if new in data or old not in data:
                continue
            _break_link(path)
            path.write_bytes(data.replace(old, new))
        elif "copy" in fix:
            source = tree / fix["copy"]
            if not (source.is_file() and path.is_file()) or source.read_bytes() == path.read_bytes():
                continue
            _break_link(path)
            shutil.copyfile(source, path)
        else:
            if os.path.lexists(path) or not (path.parent / fix["target"]).exists():
                continue
            os.symlink(fix["target"], path)
        changed.append(rel)
        notes.append(f"{rel}: {fix['why']}")
    return changed, notes


def _break_link(path: Path) -> None:
    """Never write through a symlink into the tree it was copied from."""
    if path.is_symlink():
        data = path.read_bytes()
        path.unlink()
        path.write_bytes(data)


def demo_dirs(recipe: dict, tree: Path) -> List[str]:
    out: List[str] = []
    for root in recipe.get("demo_roots", []):
        base = Path(tree) / root
        if not base.is_dir():
            continue
        out += sorted(f"{root}/{p.name}" for p in base.iterdir()
                      if p.is_dir() and f"{root}/{p.name}" not in recipe.get("not_demos", []))
    return out


def not_covered(recipe: dict, tree: Path) -> List[Tuple[str, str]]:
    """(demo directory, why it is not built) for every demo no project of the recipe is in."""
    out: List[Tuple[str, str]] = []
    for demo in demo_dirs(recipe, tree):
        if any(p["dir"] == demo or p["dir"].startswith(demo + "/") for p in recipe["projects"]):
            continue
        why = next((s["why"] for s in recipe.get("skip", [])
                    if any(fnmatch.fnmatchcase(demo, m) for m in s["match"])), None)
        out.append((demo, why or "no makefile or CMake build: an IDE project only"))
    return out

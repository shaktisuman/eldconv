"""`check` for a converted tree of many projects: build and verify each one the recipe lists."""
from __future__ import annotations

import fnmatch
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Set

from . import recipe as recipes
from . import toolshim
from .checker import REFERENCE_MARK, CheckResult, prepare_reference, run_check
from .log import NULL_LOG, Log

TREE_REPORT = "eldconv-tree.json"
TREE_MARKDOWN = "eldconv-tree.md"
TOOLS_DIR = "eldconv-tools"


@dataclass
class TreeResult:
    title: str
    projects: List[dict] = field(default_factory=list)    # {dir, status, detail}
    not_covered: List[dict] = field(default_factory=list)  # {dir, why}
    stand_ins: List[str] = field(default_factory=list)

    def count(self, status: str) -> int:
        return sum(1 for p in self.projects if p["status"] == status)

    @property
    def ok(self) -> bool:
        """Every listed project was built and passed. A missing toolchain is not a pass."""
        return bool(self.projects) and self.count("passed") == len(self.projects)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "title": self.title, "projects": self.projects,
                "not_covered": self.not_covered, "stand_ins": self.stand_ins}

    def summary(self) -> str:
        return (f"{self.count('passed')} passed, {self.count('failed')} failed, "
                f"{self.count('not run')} not run, of {len(self.projects)} project(s); "
                f"{len(self.not_covered)} demo(s) cannot be built here")

    def markdown(self) -> str:
        out = [f"# eldconv check: {self.title}", "", self.summary(), "",
               "| project | result | |", "|---|---|---|"]
        out += [f"| {p['dir']} | {p['status']} | {p['detail'].replace('|', '/')} |" for p in self.projects]
        if self.not_covered:
            out += ["", "## Demos not built", ""]
            for why in sorted({n["why"] for n in self.not_covered}):
                names = [n["dir"].rsplit("/", 1)[1] for n in self.not_covered if n["why"] == why]
                out += [f"**{why}** ({len(names)}): {', '.join(names)}", ""]
        return "\n".join(out) + "\n"


def _files(tree: Path) -> Set[str]:
    return {os.path.join(d, n) for d, _, names in os.walk(tree) for n in names}


def _remove_strays(tree: Path, before: Set[str], project: Path) -> None:
    """Delete what a build wrote outside its own directory: projects share source directories,
    and the next one must not link objects this one compiled for another CPU."""
    for f in _files(tree) - before:
        if not Path(f).is_relative_to(project):
            os.unlink(f)


def _detail(res: CheckResult) -> str:
    if res.ok:
        compared = (res.reference or {}).get("compared", 0)
        return f"{res.invocations} link(s) through eld, {compared} compared with the original linker"
    return (res.problems or ["failed"])[0][:300]


def run_tree_check(root: Path, recipe: dict, only: Optional[List[str]] = None, compare: Optional[bool] = None,
                   reference_dir: Optional[Path] = None, build_args: Optional[List[str]] = None,
                   extra_cmake: Optional[List[str]] = None, log: Log = NULL_LOG, progress=None,
                   **check_options) -> TreeResult:
    root = Path(root).resolve()
    report = json.loads((root / "eldconv-report.json").read_text())
    result = TreeResult(recipe["title"])
    projects = [p for p in recipe["projects"]
                if not only or any(fnmatch.fnmatch(p["dir"], f"*{o}*") for o in only)]
    if not only:
        result.not_covered = [{"dir": d, "why": w} for d, w in recipes.not_covered(recipe, root)]

    result.stand_ins = toolshim.make_stand_ins(root / TOOLS_DIR)
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{root / TOOLS_DIR}{os.pathsep}{old_path}"
    ref = None
    try:
        for n, project in enumerate(projects, 1):
            name = project["dir"]
            entry = {"dir": name, "status": "not run", "detail": ""}
            result.projects.append(entry)
            dst = root / name
            lacking = [r for r in project.get("needs", []) if not toolshim.have(r)]
            if not dst.is_dir() or not any(dst.iterdir()):
                entry["detail"] = "not fetched: convert again with --setup"
            elif lacking:
                entry["detail"] = "needs " + ", ".join(lacking)
            else:
                if compare is not False and ref is None:
                    ref = Path(reference_dir or root.parent / f"{root.name}.reference").resolve()
                    error = prepare_reference(Path(report["source"]), ref, root, report, log)
                    if error:
                        ref = None
                        entry["detail"] = error
                        continue
                before = _files(root), _files(ref) if ref else set()
                try:
                    res = run_check(dst, compare=compare, reference_dir=ref, reference_ready=True,
                                    build_args=project.get("args", []) + list(build_args or []),
                                    extra_cmake=project.get("cmake_args", []) + list(extra_cmake or []),
                                    pre_build=project.get("pre_build", []), log=log, **check_options)
                    entry["status"] = "passed" if res.ok else "failed"
                    entry["detail"] = _detail(res)
                except (ValueError, OSError) as e:
                    entry["status"], entry["detail"] = "failed", str(e)[:300]
                _remove_strays(root, before[0], dst)
                if ref:
                    _remove_strays(ref, before[1], ref / name)
            if progress:
                progress(f"[{n}/{len(projects)}] {entry['status']:7}  {name}"
                         + ("" if entry["status"] == "passed" else f"\n          {entry['detail']}"))
    finally:
        os.environ["PATH"] = old_path
    if ref and not (ref / REFERENCE_MARK).is_file():    # pragma: no cover - a build removed it
        (ref / REFERENCE_MARK).write_text("reference build\n")
    (root / TREE_REPORT).write_text(json.dumps(result.as_dict(), indent=2))
    (root / TREE_MARKDOWN).write_text(result.markdown())
    return result

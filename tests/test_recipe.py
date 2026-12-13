"""A tree eldconv has a recipe for: what is fetched and fixed, compiler stand-ins, the tree check."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from eldconv import recipe as recipes
from eldconv import toolshim, tree
from eldconv.generator import convert_project

needs_bash = pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")


def _write(root: Path, name: str, text: str = "") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _program(dir: Path, name: str, script: str = "#!/bin/sh\nexit 0\n") -> Path:
    path = _write(dir, name, script)
    path.chmod(0o755)
    return path


def test_freertos_recipe_is_consistent():
    recipe = recipes.load("freertos")
    dirs = [p["dir"] for p in recipe["projects"]]
    assert len(dirs) == len(set(dirs))
    assert all(f.get("why") and ("file" in f or "copy" in f or "link" in f) for f in recipe["fixups"])


def test_detect(tmp_path):
    assert recipes.detect(tmp_path) is None
    (tmp_path / "FreeRTOS/Demo").mkdir(parents=True)
    (tmp_path / "FreeRTOS-Plus/Demo").mkdir(parents=True)
    assert recipes.detect(tmp_path)["name"] == "freertos"


def test_missing_setup_lists_only_what_is_not_there(tmp_path):
    recipe = {"setup": [{"repo": ".", "submodules": ["a", "b"]},
                        {"repo": "a", "commit": "abc", "has": "port.c"}]}
    _write(tmp_path, "a/port.c")
    (tmp_path / "b").mkdir()                                  # an unfetched submodule is an empty directory
    cmds = recipes.missing_setup(recipe, tmp_path)
    assert len(cmds) == 1 and cmds[0][-1] == "b"
    _write(tmp_path, "b/x")
    assert recipes.missing_setup(recipe, tmp_path) == []


def test_setup_needs_a_checkout(tmp_path):
    recipe = {"title": "T", "setup": [{"repo": ".", "submodules": ["a"]}]}
    with pytest.raises(recipes.RecipeError):
        recipes.setup(recipe, tmp_path)


def test_fixups_are_applied_once_and_never_through_a_symlink(tmp_path):
    original = _write(tmp_path, "original.ld", "*(.rodata*)\r\n")
    tree_ = tmp_path / "tree"
    _write(tree_, "good.a", "new")
    _write(tree_, "old.a", "old")
    _write(tree_, "TCP.h")
    os.symlink(original, tree_ / "s.ld")
    recipe = {"fixups": [{"why": "w", "file": "s.ld", "old": "*(.rodata*)", "new": "*(.rodata*) *(.x)"},
                         {"why": "w", "copy": "good.a", "to": "old.a"},
                         {"why": "w", "link": "tcp.h", "target": "TCP.h"},
                         {"why": "w", "file": "absent", "old": "a", "new": "b"}]}
    changed, notes = recipes.apply_fixups(recipe, tree_)
    assert changed == ["s.ld", "old.a", "tcp.h"] and len(notes) == 3
    assert (tree_ / "s.ld").read_bytes() == b"*(.rodata*) *(.x)\r\n"
    assert original.read_bytes() == b"*(.rodata*)\r\n"
    assert (tree_ / "old.a").read_text() == "new"
    assert recipes.apply_fixups(recipe, tree_) == ([], [])


def test_demos_without_a_project_are_listed_with_a_reason(tmp_path):
    for d in ("D/built/sub", "D/AVR_x", "D/ide"):
        (tmp_path / d).mkdir(parents=True)
    recipe = {"demo_roots": ["D"], "projects": [{"dir": "D/built/sub"}],
              "skip": [{"why": "no backend", "match": ["*AVR*"]}]}
    assert recipes.not_covered(recipe, tmp_path) == [
        ("D/AVR_x", "no backend"), ("D/ide", "no makefile or CMake build: an IDE project only")]


def test_conversion_records_the_recipe_and_what_is_missing(tmp_path):
    src = tmp_path / "src"
    _write(src, "FreeRTOS/Demo/a/Makefile", "all:\n")
    (src / "FreeRTOS-Plus/Demo").mkdir(parents=True)
    report = convert_project(src, tmp_path / "dst", eld="/bin/true")
    assert report.recipe == "freertos"
    assert json.loads((tmp_path / "dst/eldconv-report.json").read_text())["recipe"] == "freertos"
    assert any(d.flag == "recipe" and "--setup" in d.message for d in report.warnings)


@needs_bash
def test_stand_ins_for_old_toolchain_names(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    _program(bin_, "arm-none-eabi-gcc")
    monkeypatch.setenv("PATH", str(bin_))
    made = toolshim.make_stand_ins(tmp_path / "tools")
    assert made == ["arm-elf-gcc"]
    assert toolshim.have(str(tmp_path / "tools/arm-elf-gcc"))
    assert not toolshim.have("arm-elf-gcc")                   # only once the directory is on PATH


@needs_bash
def test_riscv_stand_in_adds_a_c_library_and_csr_extensions(tmp_path, monkeypatch):
    log = tmp_path / "args"
    # a compiler that only finds string.h with picolibc, and only assembles CSRs with zicsr
    real = _program(tmp_path / "bin", "riscv64-unknown-elf-gcc", f"""#!/bin/bash
src=$(cat 2>/dev/null); all="$*"
if [[ $src == *string.h* ]]; then [[ $all == *picolibc* ]]; exit; fi
if [[ $src == *csrr* ]]; then [[ $all == *zicsr* ]]; exit; fi
printf '%s\\n' "$@" > {log}
""")
    monkeypatch.setenv("PATH", f"{real.parent}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert "riscv64-unknown-elf-gcc" in toolshim.make_stand_ins(tmp_path / "tools")
    subprocess.run([str(tmp_path / "tools/riscv64-unknown-elf-gcc"), "-march=rv32imac",
                    "-specs=nano.specs", "--specs=picolibc.specs", "a b.c"],
                   check=True, stdin=subprocess.DEVNULL)
    assert log.read_text().splitlines() == ["--specs=picolibc.specs", "-march=rv32imac_zicsr_zifencei", "a b.c"]


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_tree_check_reports_each_project_and_removes_strays(tmp_path, monkeypatch):
    root = tmp_path / "dst"
    _write(root, "eldconv-report.json", json.dumps({"source": str(tmp_path / "src")}))
    for d in ("a", "b"):
        _write(root, f"{d}/Makefile", "all:\n")
    (root / "shared").mkdir()
    calls = []

    class Result:
        ok, problems, invocations, reference = False, ["it broke"], 0, None

    def fake_check(dst, **kw):
        calls.append((dst.name, kw["build_args"]))
        (root / "shared/a.o").write_text("")
        (dst / "image").write_text("")
        return Result()

    monkeypatch.setattr(tree, "run_check", fake_check)
    recipe = {"title": "T", "projects": [{"dir": "a", "args": ["X=1"]}, {"dir": "b", "needs": ["no-such-cc"]},
                                         {"dir": "c"}]}
    result = tree.run_tree_check(root, recipe, compare=False)
    assert calls == [("a", ["X=1"])]
    assert [p["status"] for p in result.projects] == ["failed", "not run", "not run"]
    assert result.projects[1]["detail"] == "needs no-such-cc" and not result.ok
    assert (root / "a/image").exists() and not (root / "shared/a.o").exists()
    assert "it broke" in (root / tree.TREE_MARKDOWN).read_text()
    assert [p["dir"] for p in tree.run_tree_check(root, recipe, only=["b"], compare=False).projects] == ["b"]

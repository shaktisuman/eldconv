"""What converting FreeRTOS needed: a tree of projects with no top-level makefile, makefiles
that link through `LD = gcc`, linker scripts eld reads differently, `check` on one project."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from eldconv.checker import converted_root, project_system, split_toolchain_arg
from eldconv.converters.ldscript import MARK, ORPHANS, rewrite_linker_script
from eldconv.converters.make import needs_include
from eldconv.generator import TOOLCHAIN_FILE, convert_project
from eldconv.report import _general


def _tree(tmp_path: Path, files: dict) -> Path:
    src = tmp_path / "src"
    for name, text in files.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text(text)
    return src


def _make(cwd: Path, *args: str) -> str:
    return subprocess.run(["make", "-s", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


# ------------------------------------------------------------------ makefiles

def test_every_makefile_is_an_entry_point_without_a_top_level_one():
    assert needs_include("all:\n", "all:\n", 3, "Makefile", rooted=False)
    assert not needs_include("all:\n", "all:\n", 3, "Makefile", rooted=True)
    assert not needs_include("all:\n", "all:\n", 3, "Makefile.in", rooted=False)   # a fragment there
    assert not needs_include("all:\n", "all:\n", 3, "rules.mk", rooted=False)


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_project_of_a_rootless_tree_selects_eld(tmp_path):
    show = "show:\n\t@echo $(LDFLAGS) / $(LD)\n"
    src = _tree(tmp_path, {"Demo/a/build/Makefile": show, "Demo/b/Makefile": "LD = arm-none-eabi-gcc\n" + show,
                           "Demo/c/Makefile": "CROSS = x-\nLD := $(CROSS)ld\n" + show})
    dst = tmp_path / "dst"
    convert_project(src, dst, eld="/bin/true")
    shim = dst / "eld-bin"
    assert f"-B{shim}/" in _make(dst / "Demo/a/build", "show")
    # a compiler driver stays the driver: eld comes from -B; a linker is replaced
    assert _make(dst / "Demo/b", "show").endswith("/ arm-none-eabi-gcc\n")
    assert _make(dst / "Demo/c", "show").endswith(f"/ {shim}/ld\n")


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_x86_64_linux_builds_avoid_copy_relocations(tmp_path):
    cc = tmp_path / "cc"
    cc.write_text('#!/bin/sh\n[ "$1" = -dumpmachine ] && { echo "$MACHINE"; exit 0; }\nexit 0\n')
    cc.chmod(0o755)
    src = _tree(tmp_path, {"Makefile": f"CC = {cc}\nshow:\n\t@echo [$(CFLAGS)]\n"})
    dst = tmp_path / "dst"
    convert_project(src, dst, eld="/bin/true")

    def show(machine: str, *args: str) -> str:
        # in the environment: before 4.4, make does not pass its command line on to $(shell)
        return subprocess.run(["make", "-s", "show", *args], cwd=dst, check=True, capture_output=True,
                              text=True, env={**os.environ, "MACHINE": machine}).stdout

    assert "-mno-direct-extern-access" in show("x86_64-linux-gnu")
    assert "-mno-direct" not in show("arm-none-eabi")
    assert "-mno-direct" not in show("x86_64-linux-gnu", "ELDCONV_KEEP_DIRECT_ACCESS=1")


def test_cmake_project_in_a_make_tree_gets_a_toolchain_file(tmp_path):
    src = _tree(tmp_path, {"Demo/a/Makefile": "all:\n", "Demo/b/CMakeLists.txt": "project(b C)\n"})
    dst = tmp_path / "dst"
    convert_project(src, dst, eld="/bin/true")
    assert (dst / TOOLCHAIN_FILE).is_file()
    assert "CMAKE_TRY_COMPILE_PLATFORM_VARIABLES ELDCONV_ORIGINAL_TOOLCHAIN" in (dst / TOOLCHAIN_FILE).read_text()
    assert converted_root(dst / "Demo/b") == dst and converted_root(dst) == dst
    assert project_system(dst / "Demo/a", dst) == "make"
    assert project_system(dst / "Demo/b", dst) == "cmake"
    with pytest.raises(ValueError):
        project_system(dst / "Demo", dst)


def test_toolchain_file_argument_is_chained_not_overriding(tmp_path):
    root, ref = tmp_path / "dst", tmp_path / "dst.reference"
    eld_args, ref_args = split_toolchain_arg(["-DCMAKE_TOOLCHAIN_FILE=arm.cmake", "-GNinja"],
                                             root / "demo", root, ref)
    assert eld_args == [f"-DELDCONV_ORIGINAL_TOOLCHAIN={root}/demo/arm.cmake", "-GNinja"]
    assert ref_args == [f"-DCMAKE_TOOLCHAIN_FILE={ref}/demo/arm.cmake", "-GNinja"]


# ------------------------------------------------------------------ linker scripts

def test_libraries_named_by_section_patterns_become_inputs():
    text = ("SECTIONS {\n  .text : { *(.text*) libfoo.a:x.o(.text) *libbar.a(.text) }\n"
            "  /DISCARD/ : { libc.a ( * ) libm.a ( * ) /* libz.a(*) */ }\n}\n")
    new, diags = rewrite_linker_script(text, "a.ld")
    assert new.startswith(text) and new.endswith(f"{MARK}\nINPUT(libc.a libm.a)\n")
    assert [(d.flag, d.line) for d in diags] == [("libc.a", 3), ("libm.a", 3)]
    assert rewrite_linker_script(new, "a.ld") == (new, [])
    assert rewrite_linker_script("INPUT(libc.a)\n" + text.replace("libm.a ( * ) ", ""))[1] == []


def test_location_counter_offsets_are_written_from_the_section_start():
    text = ("SIZE = 32K;\nEND = ORIGIN(RAM) + 4;\nSECTIONS {\n  .a : { *(a) . = SIZE; }\n"
            "  .b : { . = 0x10; . = . + SIZE; . += 8; . = ALIGN(8); . = END; }\n}\n")
    new, diags = rewrite_linker_script(text, "a.ld")
    assert ".a : { HIDDEN(__eldconv_start_1 = .); *(a) . = __eldconv_start_1 + (SIZE); }" in new
    assert "HIDDEN(__eldconv_start_2 = .); . = __eldconv_start_2 + (0x10); . = . + SIZE; . += 8; " \
           ". = ALIGN(8); . = END; }" in new                        # only plain numbers
    assert len(diags) == 2


def test_loadaddr_of_a_marker_section_becomes_the_next_sections():
    text = ("SECTIONS {\n  .data.start : { _lma = LOADADDR(.data.start); } >ram AT>rom\n"
            "  .data : { *(.data) } >ram AT>rom\n}\n")
    new, _ = rewrite_linker_script(text, "a.ld")
    assert ".data.start : { } >ram AT>rom" in new
    assert new.index("_lma = LOADADDR(.data);") > new.index("*(.data)")
    other = text.replace(".data : { *(.data) } >ram AT>rom", ".data : { *(.data) } >ram AT>ram2")
    assert rewrite_linker_script(other, "a.ld") == (other, [])      # another region: not the same address


def test_orphan_bss_sections_are_collected_after_bss():
    text = ("SECTIONS {\r\n  .bss : { *(.bss) *(COMMON) } >RAM\r\n  .heap : { end = .; } >RAM\r\n}\r\n")
    new, _ = rewrite_linker_script(text, "a.ld")
    assert f"}} >RAM\r\n\r\n  {ORPHANS} : {{ *(.bss.*) }} >RAM\r\n  .heap" in new
    for listed in (text.replace("*(.bss)", "*(.bss*)"), text.replace("*(.bss)", "*(.bss .bss.*)"),
                   text.replace("end = .;", "*(.bss.noinit)"), "SECTIONS { .bss : { *(.bss) } }\n"):
        assert rewrite_linker_script(listed, "a.ld") == (listed, [])


def test_convert_rewrites_linker_scripts(tmp_path):
    script = "SECTIONS { /DISCARD/ : { libc.a(*) } }\n"
    src = _tree(tmp_path, {"Makefile": "all:\n", "board/flash.ld": script})
    report = convert_project(src, tmp_path / "dst", eld="/bin/true")
    assert "board/flash.ld" in report.files_rewritten
    assert "INPUT(libc.a)" in (tmp_path / "dst/board/flash.ld").read_text()
    assert (src / "board/flash.ld").read_text() == script


# ------------------------------------------------------------------ report

def test_a_problem_about_an_output_with_findings_is_still_shown():
    outputs = [{"output": "/a.elf", "differences": [{"level": "warn", "what": "needed", "message": "extra"}]}]
    items = ["/a.elf: extra (compared with /ref/a.elf)", "/a.elf: undefined data symbol(s)"]
    assert _general(items, outputs) == items[1:]


def test_memory_regions_get_the_attributes_eld_places_orphans_by():
    text = ("MEMORY { flash : ORIGIN = 0, LENGTH = 1M\n ram\t: ORIGIN = 0x300000, LENGTH = 64K }\n"
            "REGION_ALIAS(\"DATA\", ram);\n"
            "SECTIONS {\n  .text : { *(.text) } > flash\n  .data : { *(.data) } > DATA AT> flash\n"
            "  .debug_info 0 : { *(.debug_info) }\n}\n")
    new, diags = rewrite_linker_script(text, "a.ld")
    assert "flash (rx) : ORIGIN" in new and "ram (rwx)\t: ORIGIN" in new and diags[0].flag == "MEMORY"
    assert rewrite_linker_script(new, "a.ld") == (new, [])
    # a section with no region: GNU ld would pick one by the attributes, so none are added
    loose = text.replace("*(.text) } > flash", "*(.text) }")
    assert rewrite_linker_script(loose, "a.ld") == (loose, [])
    one = "MEMORY { SRAM(rx) : ORIGIN = 0, LENGTH = 252 }\nSECTIONS { .text : { *(.text) } >SRAM }\n"
    assert "SRAM(rwx) : ORIGIN" in rewrite_linker_script(one, "a.ld")[0]


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_copy_relocation_flag_stays_off_cross_compiles(tmp_path):
    cc = tmp_path / "cc"
    cc.write_text('#!/bin/sh\n[ "$1" = -dumpmachine ] && echo x86_64-linux-gnu\nexit 0\n')
    cc.chmod(0o755)
    src = _tree(tmp_path, {"Makefile": "CFLAGS += -march=rv32imac\nshow:\n\t@echo [$(CFLAGS)]\n"})
    convert_project(src, tmp_path / "dst", eld="/bin/true")
    assert "-mno-direct" not in _make(tmp_path / "dst", "show", f"CC={cc}")


def test_driver_options_in_ldflags_do_not_reach_eld(tmp_path):
    src = _tree(tmp_path, {"Makefile": "all:\n"})
    dst = tmp_path / "dst"
    out = tmp_path / "args"
    fake = tmp_path / "ld.eld"
    fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {out}\n")
    fake.chmod(0o755)
    convert_project(src, dst, eld=str(fake))
    shim = dst / "eld-bin"
    subprocess.run([str(shim / "ld"), "-r", f"-B{shim}/", "-fno-use-linker-plugin", "-Bstatic", "a b.o"],
                   check=True)
    assert out.read_text().splitlines() == ["-r", "-Bstatic", "a b.o"]


def test_no_content_sections_leave_the_flash_load_region():
    text = ("SECTIONS {\n  .data : { *(.data) } >ram AT>rom\n  .bss : { *(.sbss*) *(.bss) *(COMMON) } >ram AT>rom\n"
            "  .bss.boot : { *(.data.boot) } >ram AT>rom\n  _bss_lma = LOADADDR(.bss);\n}\n")
    new, diags = rewrite_linker_script(text, "a.ld")
    assert "*(COMMON) } >ram AT>ram" in new and "*(.data) } >ram AT>rom" in new
    assert "*(.data.boot) } >ram AT>rom" in new                  # it loads something, whatever its name
    assert f"{ORPHANS} : {{ *(.bss.*) }} >ram AT>ram" in new
    assert [(d.level, d.flag) for d in diags] == [("info", ".bss.*"), ("warn", ".bss AT>rom")]


def test_a_read_only_region_does_not_take_every_allocated_orphan():
    text = ("MEMORY { rom (rxa) : ORIGIN = 0, LENGTH = 1M\n ram (wxa) : ORIGIN = 0x80000, LENGTH = 1M }\n"
            "SECTIONS { .text : { *(.text) } >rom }\n")
    new, _ = rewrite_linker_script(text, "a.ld")
    assert "rom (rx) : ORIGIN" in new and "ram (wxa) : ORIGIN" in new


def test_eh_frame_left_to_the_linker_goes_into_text():
    text = ("MEMORY { FLASH (rx) : ORIGIN = 0x00000000, LENGTH = 1M\n RAM (rwx) : ORIGIN = 0x20000000, LENGTH = 1M }\n"
            "SECTIONS { .text : { *(.text*) } > FLASH\n .data : { *(.data) } > RAM AT > FLASH }\n")
    new, _ = rewrite_linker_script(text, "a.ld")
    assert "*(.text*)   KEEP(*(.eh_frame))   } > FLASH" in new
    for fine in (text.replace("0x00000000", "0x08000000"), text.replace("*(.text*)", "*(.text*) *(.eh_frame)")):
        assert rewrite_linker_script(fine, "a.ld") == (fine, [])

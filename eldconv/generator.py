"""Generate a converted copy of a project that links with eld."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from . import __version__, execstack
from . import recipe as recipes
from .converters.cmake import rewrite_cmake_cache_text, rewrite_cmake_presets_text, rewrite_cmake_text
from .converters.gn import ARGS_GN, rewrite_gn_text, rewrite_ninja_text
from .converters.autotools import (BUILD_SH_AUTOTOOLS, PATCH_LIBTOOL_SH, patch_libtool_text,
                                   rewrite_automake, rewrite_configure_ac)
from .converters.ldscript import SCRIPT_SUFFIXES, rewrite_linker_script
from .converters.make import ENTRY_POINT_NAMES, needs_include, rewrite_make_text
from .converters.meson import BUILD_SH_MESON, inject_selection, rewrite_meson_text
from .detect import (BuildInfo, SKIP_DIRS, classify_file, detect, iter_build_files,
                     looks_like_build_output)
from .log import NULL_LOG, Log
from .mapping import Diag
from .obstacles import scan as scan_obstacles

from . import SHIM_DIR  # noqa: E402
TOOLCHAIN_FILE = "eld-toolchain.cmake"
PROJECT_INCLUDE = "eld-project-include.cmake"
MK_FILE = "eld.mk"
REPORT_JSON = "eldconv-report.json"
REPORT_MD = "eldconv-report.md"
BUILD_SCRIPT = "build-eld.sh"
STACK_HELPER = "eldconv-stack.py"   # the shim's GNU-ld-style PT_GNU_STACK decision
ARGS_GN_FILE = "eld-args.gn"

SHIM_LD = r"""#!/bin/sh
# eldconv shim: hands the link to ld.eld.
#  - Drops `-plugin <liblto_plugin.so|LLVMgold.so>`: eld cannot load either (it does
#    LLVM LTO itself and has no GCC plugin support). With GCC's plugin, GCC's
#    `-plugin-opt=` arguments go too; with LLVMgold.so they are kept, because eld
#    understands LLVM's (-plugin-opt=O2, mcpu=, thinlto, ...).
#  - Adds GNU ld's "supported targets" line to `--help` so libtool enables shared libraries.
#  - Decides the stack from the inputs' .note.GNU-stack sections, as GNU ld does, and
#    passes eld `-z execstack` or `-z noexecstack` (eld itself writes no PT_GNU_STACK
#    otherwise); see eldconv-stack.py.
#  - Logs the final argv when ELDCONV_LINK_LOG is set (used by `eldconv check`), with a
#    copy of each response file it names.
# ELDCONV_ELD overrides the ld.eld below; ELDCONV_KEEP_GCC_PLUGIN disables the filter.
# (ELDCONV_KEEP_Z_HINTS likewise disables the -z hint filter further down, and
# ELDCONV_KEEP_STACK the stack decision.)
ELD="${ELDCONV_ELD:-@ELD@}"
# Rebuilding "$@" costs O(n) per argument, seconds on a link with thousands of inputs, so
# the filters below only run when one pass finds something for them to remove.
plug=0; zh=0; rsp=0; stk=0; own=0; prev=
for a in "$@"; do
  case "$a" in
    *liblto_plugin*|*LLVMgold*) plug=1;;
    -fno-use-linker-plugin|-B@SHIM_DIR@|-B@SHIM_DIR@/) own=1;;
    -zibt|-zshstk|-zibtplt|-zcet-report=*|-zorigin|-zrewrite-endbr) zh=1;;
    -zexecstack|-znoexecstack|-r|--relocatable|-relocatable|-i|-Ur|--help|--version|-v|-V) stk=1;;
    @?*) rsp=1;;
  esac
  if [ "$prev" = -z ]; then
    case "$a" in
      ibt|shstk|ibtplt|cet-report=*|origin|rewrite-endbr) zh=1;;
      execstack|noexecstack) stk=1;;
    esac
  fi
  prev="$a"
done
kp=1; [ -z "$ELDCONV_KEEP_GCC_PLUGIN" ] || { kp=0; plug=0; }
kz=1; [ -z "$ELDCONV_KEEP_Z_HINTS" ] || { kz=0; zh=0; }
# GCC hands collect2's arguments to ld in a response file (`@/tmp/ccXXXXXX`, one argument
# per line) when it was given one itself, so the same filters apply inside it: a filtered
# copy replaces it, and ld.eld runs as a child so that the copy can be removed afterwards.
tmp=
if [ $rsp = 1 ] && [ $((kp + kz)) -gt 0 ]; then
  n=$#; i=0
  while [ $i -lt $n ]; do
    a="$1"; shift; i=$((i+1))
    case "$a" in
      @?*)
        f="${a#@}"
        if [ -f "$f" ] && [ -r "$f" ] && { [ -n "$tmp" ] || tmp=$(mktemp -d "${TMPDIR:-/tmp}/eldconv.XXXXXX"); }; then
          t="$tmp/$i.rsp"
          if awk -v plug=$kp -v z=$kz '
              { a[NR] = $0 }
              END {
                gcc = 0
                for (i = 1; i <= NR; i++) if (a[i] ~ /liblto_plugin/) gcc = 1
                hint = "^(ibt|shstk|ibtplt|cet-report=.*|origin|rewrite-endbr)$"
                for (i = 1; i <= NR; i++) {
                  x = a[i]
                  if (plug && (x == "-plugin" || x == "--plugin") && i < NR && a[i+1] ~ /liblto_plugin|LLVMgold/) { i++; drop = 1; continue }
                  if (plug && x ~ /^--?plugin=.*(liblto_plugin|LLVMgold)/) { drop = 1; continue }
                  if (plug && gcc && x ~ /^--?plugin-opt=/) { drop = 1; continue }
                  if (z && x == "-z" && i < NR && a[i+1] ~ hint) { i++; drop = 1; continue }
                  if (z && x ~ /^-z./ && substr(x, 3) ~ hint) { drop = 1; continue }
                  print x
                }
                exit !drop
              }' "$f" > "$t"; then
            a="@$t"
          fi
        fi;;
    esac
    set -- "$@" "$a"
  done
fi
if [ $plug = 1 ]; then
  gccplugin=0
  for a in "$@"; do
    case "$a" in *liblto_plugin*) gccplugin=1;; esac
  done
  skip=0; n=$#; i=0
  while [ $i -lt $n ]; do
    a="$1"; shift; i=$((i+1))
    if [ $skip = 1 ]; then skip=0; continue; fi
    case "$a" in
      -plugin|--plugin)
        if [ $i -lt $n ]; then
          case "$1" in *liblto_plugin*|*LLVMgold*) skip=1; continue;; esac
        fi;;
      -plugin=*liblto_plugin*|--plugin=*liblto_plugin*|-plugin=*LLVMgold*|--plugin=*LLVMgold*) continue;;
      -plugin-opt=*|--plugin-opt=*)
        if [ $gccplugin = 1 ]; then continue; fi;;
    esac
    set -- "$@" "$a"
  done
fi
#  - Drops the compiler-driver options eldconv adds to LDFLAGS when a makefile hands LDFLAGS to
#    the linker itself (`$(LD) $(LDFLAGS)`): eld would ignore them with a warning.
if [ $own = 1 ]; then
  n=$#; i=0
  while [ $i -lt $n ]; do
    a="$1"; shift; i=$((i+1))
    case "$a" in -fno-use-linker-plugin|-B@SHIM_DIR@|-B@SHIM_DIR@/) continue;; esac
    set -- "$@" "$a"
  done
fi
#  - Drops `-z` hints eld rejects and that are safe to lose (x86 CET, DF_ORIGIN, ...).
#    Build systems that probe for them at build time compose them into LDFLAGS where
#    no static conversion can see them. ELDCONV_KEEP_Z_HINTS disables the filter.
if [ $zh = 1 ]; then
  skip=0; n=$#; i=0
  while [ $i -lt $n ]; do
    a="$1"; shift; i=$((i+1))
    case "$a" in
      -z)
        if [ $i -lt $n ]; then
          case "$1" in ibt|shstk|ibtplt|cet-report=*|origin|rewrite-endbr) shift; i=$((i+1)); continue;; esac
        fi;;
      -zibt|-zshstk|-zibtplt|-zcet-report=*|-zorigin|-zrewrite-endbr) continue;;
    esac
    set -- "$@" "$a"
  done
fi
# GNU ld derives PT_GNU_STACK from the inputs; eld writes it only when told to.
if [ $stk = 0 ] && [ $# -gt 0 ] && [ -z "$ELDCONV_KEEP_STACK" ]; then
  case "$0" in */*) here="${0%/*}";; *) here="@SHIM_DIR@";; esac
  py="@PYTHON@"
  [ -x "$py" ] || py=$(command -v python3 2>/dev/null) || py=
  if [ ! -f "$here/eldconv-stack.py" ]; then
    :
  elif [ -n "$py" ]; then
    z=$("$py" -I -S "$here/eldconv-stack.py" "$@") && [ -n "$z" ] && set -- "$@" "$z"
  else
    echo "$0: warning: no python3 to read the inputs' .note.GNU-stack; the output gets no PT_GNU_STACK" >&2
  fi
fi
if [ -n "$ELDCONV_LINK_LOG" ]; then
  rec=
  if [ $rsp = 1 ]; then
    # `check` reads the link from its response files, which the driver deletes once the
    # link is done: log a copy of each
    d="$ELDCONV_LINK_LOG.rsp"
    mkdir -p "$d"
    rec=$(for a in "$@"; do
      case "$a" in
        @?*) if [ -f "${a#@}" ] && c=$(mktemp "$d/XXXXXXXX") && cp "${a#@}" "$c"; then a="@$c"; fi;;
      esac
      printf '%s\037' "$a"
    done)
  elif [ $# -gt 0 ]; then
    rec=$(printf '%s\037' "$@")
  fi
  # one record, one write(): parallel links (make -j) must not interleave their lines
  printf '%s\037%s\n' "$PWD" "$rec" >> "$ELDCONV_LINK_LOG"
fi
# libtool enables shared libraries only if `ld --help` mentions ": supported targets: ... elf"
# (GNU ld's wording). eld's help does not say so, and libtool would silently build static
# libraries only; so say it, for the targets eld does link.
for a in "$@"; do
  if [ "$a" = "--help" ]; then
    "$ELD" "$@"; rc=$?
    echo "$0: supported targets: elf64-little elf64-big elf32-little elf32-big"
    [ -z "$tmp" ] || rm -rf "$tmp"
    exit $rc
  fi
done
if [ -n "$tmp" ]; then
  "$ELD" "$@"; rc=$?
  rm -rf "$tmp"
  exit $rc
fi
exec "$ELD" "$@"
"""

TOOLCHAIN_CMAKE = """# Generated by eldconv @VERSION@ -- selects Qualcomm eld as the linker.
# Usage: cmake -S <src> -B <build> -DCMAKE_TOOLCHAIN_FILE=<src>/eld-toolchain.cmake
#        [-DELDCONV_ORIGINAL_TOOLCHAIN=<orig-toolchain.cmake>]
# The linker path is baked into eld-bin/ld; override it by exporting ELDCONV_ELD
# in the environment of both the configure and the build step.
set(ELD_LINKER "$ENV{ELDCONV_ELD}" CACHE FILEPATH "ld.eld override in effect (env ELDCONV_ELD)")
set(ELD_SHIM_DIR "${CMAKE_CURRENT_LIST_DIR}/@SHIM@")
set(ELD_SHIM_LD "${ELD_SHIM_DIR}/ld")
set(ELD_SELECT_FLAGS "-B${ELD_SHIM_DIR}/@NOPLUGIN@")
# GCC LTO objects are compiled "fat" so they still link without GCC's LTO plugin.
set(ELDCONV_GCC_FAT_LTO @FATLTO@)
if(DEFINED ELDCONV_ORIGINAL_TOOLCHAIN)
  include("${ELDCONV_ORIGINAL_TOOLCHAIN}")
  # try_compile projects read this file again, and need the cross compiler too
  list(APPEND CMAKE_TRY_COMPILE_PLATFORM_VARIABLES ELDCONV_ORIGINAL_TOOLCHAIN)
endif()
@ORIG_INCLUDE@
# 1) _INIT flags: honoured on first configure.
foreach(_k EXE SHARED MODULE)
  string(APPEND CMAKE_${_k}_LINKER_FLAGS_INIT " ${ELD_SELECT_FLAGS}")
endforeach()
# 2) project-include hook: survives CMakeLists that overwrite CMAKE_*_LINKER_FLAGS.
set(_eld_project_include "${CMAKE_CURRENT_LIST_DIR}/@PROJECT_INCLUDE@")
if(DEFINED CMAKE_PROJECT_INCLUDE AND
   NOT "${CMAKE_PROJECT_INCLUDE}" STREQUAL "${_eld_project_include}")
  # chain the project's own hook instead of silently replacing it
  set(ELD_CHAINED_PROJECT_INCLUDE "${CMAKE_PROJECT_INCLUDE}")
endif()
set(CMAKE_PROJECT_INCLUDE "${_eld_project_include}")
set(CMAKE_LINKER "${ELD_SHIM_LD}" CACHE FILEPATH "eld shim" FORCE)
"""

PROJECT_INCLUDE_CMAKE = """# Generated by eldconv -- included after every project() call.
if(DEFINED ELD_CHAINED_PROJECT_INCLUDE)
  include("${ELD_CHAINED_PROJECT_INCLUDE}")
endif()
if(DEFINED ELD_SELECT_FLAGS)
  separate_arguments(_eld_sel NATIVE_COMMAND "${ELD_SELECT_FLAGS}")
  add_link_options(${_eld_sel})
endif()
if(CMAKE_C_COMPILER_ID STREQUAL "GNU" OR CMAKE_CXX_COMPILER_ID STREQUAL "GNU")
  # keep collect2 from handing eld GCC's liblto_plugin (the shim also strips it)
  add_link_options(-fno-use-linker-plugin)
  if(ELDCONV_GCC_FAT_LTO)
    # eld cannot use GCC's LTO plugin: slim LTO objects would link with no code.
    add_compile_options($<$<COMPILE_LANG_AND_ID:C,GNU>:-ffat-lto-objects>
                        $<$<COMPILE_LANG_AND_ID:CXX,GNU>:-ffat-lto-objects>)
  endif()
endif()
# eld emits no x86_64 copy relocations: reach shared-library data through the GOT, or a program
# using stdout and the like segfaults. ELDCONV_KEEP_DIRECT_ACCESS=1 turns this off.
if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(x86_64|AMD64|amd64)$"
   AND "$ENV{ELDCONV_KEEP_DIRECT_ACCESS}" STREQUAL "")
  foreach(_lang C CXX)
    if(NOT CMAKE_${_lang}_COMPILER_ID)
      continue()
    endif()
    set(_eld_got -fPIC)
    if(CMAKE_${_lang}_COMPILER_ID STREQUAL "GNU" AND CMAKE_${_lang}_COMPILER_VERSION VERSION_GREATER_EQUAL 12)
      set(_eld_got -mno-direct-extern-access)
    elseif(CMAKE_${_lang}_COMPILER_ID MATCHES "Clang" AND CMAKE_${_lang}_COMPILER_VERSION VERSION_GREATER_EQUAL 16)
      set(_eld_got -fno-direct-access-external-data)
    endif()
    add_compile_options($<$<COMPILE_LANGUAGE:${_lang}>:${_eld_got}>)
  endforeach()
endif()
"""

COMPILER_PATH_MK = """# GCC and Clang also look for `ld` in COMPILER_PATH. Exported, it reaches every
# recipe and every sub-make, however they compose their own LDFLAGS -- which a
# recursive build's sub-makefiles are free to overwrite.
export COMPILER_PATH := $(ELD_SHIM_DIR)$(if $(COMPILER_PATH),:$(COMPILER_PATH),)
"""

# Kbuild builds host tools (fixdep, ...) with HOSTCC next to the target: the host/target split
# is the build's own, and an exported COMPILER_PATH would drag the host tools through eld too.
COMPILER_PATH_MK_KBUILD = """# Kbuild (Linux): host tools stay on the host linker, so COMPILER_PATH is not exported;
# the target links take LD / -B from here.
"""

ELD_MK = """# Generated by eldconv @VERSION@ -- include at the end of each Makefile.
ifndef ELD_MK_INCLUDED
ELD_MK_INCLUDED := 1
ELD ?= @ELD@
ELD_SHIM_DIR := $(abspath $(patsubst %/,%,$(dir $(lastword $(MAKEFILE_LIST))))/@SHIM@)
ELD_SHIM_LD := $(ELD_SHIM_DIR)/ld
ELD_SELECT_FLAGS := -B$(ELD_SHIM_DIR)/@NOPLUGIN@
export ELDCONV_ELD := $(ELD)
LDFLAGS += $(ELD_SELECT_FLAGS)
# LD is replaced only where it names a linker. A makefile that links with
# $(LD) = some gcc or clang gets eld from the -B flag and COMPILER_PATH instead.
ifneq ($(filter ld ld.% %-ld %-ld.bfd %-ld.gold %-ld.lld mold,$(notdir $(firstword $(LD)))),)
LD := $(ELD_SHIM_LD)
export LD
endif@FATLTO_MK@
@COPY_RELOCS_MK@@COMPILER_PATH_MK@# Recursive builds ($(MAKE) -C sub) inherit these, so sub-makefiles do not need
# to include this file themselves.
export ELD ELD_SHIM_DIR ELD_SHIM_LD ELD_SELECT_FLAGS
endif
"""

# eld's x86_64 backend emits no copy relocations, so a program that uses a shared library's data
# (stdout, environ, C++ vtables) links and then segfaults. Compiled to reach external data through
# the GOT it needs none. The first flag the compiler takes: GCC 12+, Clang, anything older.
COPY_RELOCS_MK = """# eld emits no x86_64 copy relocations: reach shared-library data through the GOT, or a
# program using stdout and the like segfaults. ELDCONV_KEEP_DIRECT_ACCESS=1 turns this off.
# A makefile that names another CPU in CFLAGS compiles for it, whatever CC says; one that leaves
# CC alone may compile with $(GCC).
ifeq ($(ELDCONV_KEEP_DIRECT_ACCESS)$(filter -ffreestanding -mcmodel=kernel -march=rv% -mabi=ilp32% -mabi=lp64% -mcpu=% -mthumb,$(CFLAGS)),)
ELD_CC := $(if $(filter default,$(origin CC)),$(or $(GCC),$(CC)),$(CC))
ELD_CC_MACHINE := $(shell $(ELD_CC) -dumpmachine 2>/dev/null)
ifneq ($(and $(filter x86_64-%,$(ELD_CC_MACHINE)),$(findstring linux,$(ELD_CC_MACHINE))),)
ELD_GOT_FLAG := $(shell for f in -mno-direct-extern-access -fno-direct-access-external-data -fPIC; do \\
  $(ELD_CC) $$f -Werror -E -x c /dev/null >/dev/null 2>&1 && { echo $$f; break; }; done)
CFLAGS += $(ELD_GOT_FLAG)
CXXFLAGS += $(ELD_GOT_FLAG)
endif
endif
"""

BUILD_SH_CMAKE = """#!/bin/sh
# Generated by eldconv -- configure & build with eld.
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
BUILD="${1:-$SRC/build-eld}"
ELD="${ELDCONV_ELD:-@ELD@}"
export ELDCONV_ELD="$ELD"
cmake -S "$SRC" -B "$BUILD" -DCMAKE_TOOLCHAIN_FILE="$SRC/@TOOLCHAIN@" \\
      -DCMAKE_VERBOSE_MAKEFILE=ON @EXTRA@
cmake --build "$BUILD" -j"${JOBS:-$(nproc 2>/dev/null || echo 4)}"
"""

BUILD_SH_GN = """#!/bin/sh
# Generated by eldconv -- configure & build a GN/Ninja tree with eld.
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
# OUT is relative to the tree, wherever this script is run from: gn reads a relative out
# dir against the current directory
OUT="${1:-out/eld}"
ELD="${ELDCONV_ELD:-@ELD@}"
export ELDCONV_ELD="$ELD"
cd "$SRC"
mkdir -p "$OUT"
# once: a second run must not append the same args again
if ! grep -qxF '@MARK@' "$OUT/args.gn" 2>/dev/null; then
  cat "@ARGS@" >> "$OUT/args.gn"
fi
gn gen "$OUT" --root="$SRC"
ninja -C "$OUT"
"""

BUILD_SH_NINJA = """#!/bin/sh
# Generated by eldconv -- build a Ninja tree with eld.
# The shim is baked into the link rules of build.ninja, so there is nothing to
# configure; ELDCONV_ELD overrides which ld.eld those rules end up calling.
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
ELD="${ELDCONV_ELD:-@ELD@}"
export ELDCONV_ELD="$ELD"
ninja -C "$SRC/@DIR@" -j"${JOBS:-$(nproc 2>/dev/null || echo 4)}" "$@"
"""

BUILD_SH_MAKE = """#!/bin/sh
# Generated by eldconv -- build with eld.
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
ELD="${ELDCONV_ELD:-@ELD@}"
export ELDCONV_ELD="$ELD"
make -C "$SRC" ELD="$ELD" -j"${JOBS:-$(nproc 2>/dev/null || echo 4)}" "$@"
"""


FATLTO_MK = """
# GCC LTO: eld cannot load GCC's LTO plugin, so compile fat LTO objects.
CFLAGS += -ffat-lto-objects
CXXFLAGS += -ffat-lto-objects"""

LTO_RE = re.compile(r"(?<![\w-])-flto\b|INTERPROCEDURAL_OPTIMIZATION\s*\(?\s*(?:ON|TRUE|1|YES)\b"
                    r"|\bb_lto\s*[=:]\s*['\"]?true|CHECK_IPO_SUPPORTED", re.I)


def _uses_lto(files: List[Path]) -> bool:
    for f in files:
        try:
            if LTO_RE.search(f.read_text(errors="replace")):
                return True
        except OSError:
            continue
    return False


@dataclass
class ConversionReport:
    source: str
    dest: str
    eld: str
    build: dict
    files_rewritten: List[str] = field(default_factory=list)
    diagnostics: List[Diag] = field(default_factory=list)
    generated: List[str] = field(default_factory=list)
    version: str = __version__
    recipe: Optional[str] = None

    @property
    def errors(self) -> List[Diag]:
        return [d for d in self.diagnostics if d.level == "error"]

    @property
    def warnings(self) -> List[Diag]:
        return [d for d in self.diagnostics if d.level == "warn"]

    def as_dict(self) -> dict:
        return {"version": self.version, "source": self.source, "dest": self.dest, "eld": self.eld,
                "build": self.build, "recipe": self.recipe, "files_rewritten": self.files_rewritten,
                "generated": self.generated,
                "diagnostics": [d.as_dict() for d in self.diagnostics],
                "summary": {"errors": len(self.errors), "warnings": len(self.warnings),
                            "info": len([d for d in self.diagnostics if d.level == "info"])}}

    def markdown(self) -> str:
        lines = ["# eldconv report", "",
                 f"- source: `{self.source}`", f"- dest: `{self.dest}`", f"- eld: `{self.eld}`",
                 f"- build system: {self.build.get('system')} / toolchain: {self.build.get('toolchain')}"
                 f" / source linker: {self.build.get('linker')}"
                 f"{' (assumed)' if self.build.get('linker_assumed') else ''}", "",
                 f"**{len(self.errors)} errors, {len(self.warnings)} warnings**", ""]
        if self.files_rewritten:
            lines += ["## Rewritten files"] + [f"- {f}" for f in self.files_rewritten] + [""]
        if self.generated:
            lines += ["## Generated files"] + [f"- {f}" for f in self.generated] + [""]
        if self.diagnostics:
            lines += ["## Diagnostics"]
            for d in self.diagnostics:
                loc = (f"{d.file}:{d.line}: " if d.line else f"{d.file}: ") if d.file else ""
                lines.append(f"- [{d.level}] {loc}`{d.flag}` — {d.message}")
            lines.append("")
        if self.build.get("evidence"):
            lines += ["## Detection evidence"] + [f"- {e}" for e in self.build["evidence"]] + [""]
        return "\n".join(lines)


def read_build_file(p: Path) -> str:
    """Read a build file preserving bytes we cannot decode (latin-1 comments etc.)
    and without translating line endings, so a CRLF file stays CRLF."""
    with open(p, "r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        return fh.read()


def write_build_file(p: Path, text: str) -> None:
    with open(p, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        fh.write(text)


def _write(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()  # replace the link, never write through it
    path.write_text(text)
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _copy_tree(src: Path, dst: Path, exclude_build_dirs: bool) -> None:
    def ignore(d, names):
        ign = set()
        for n in names:
            path = Path(d) / n
            if n in (".git", ".hg", ".svn", "__pycache__"):
                ign.add(n)
            elif exclude_build_dirs and n in SKIP_DIRS and path.is_dir():
                if looks_like_build_output(path):
                    ign.add(n)
        return ign
    shutil.copytree(src, dst, ignore=ignore, symlinks=True, dirs_exist_ok=False)


def _check_surface_version(eld: str, report: "ConversionReport", log: Log) -> None:
    """Warn when the eld being targeted is not the one the surface describes."""
    from .surface import active, active_target, eld_version
    s = active()
    if s is None:
        report.diagnostics.append(Diag("info", "eld surface",
                                       "disabled: options eld rejects are not filtered out"))
        return
    t = active_target()
    if t:
        how = (f"what eld accepts for {t} links" if t in s.targets else
               f"what eld accepts for any target (the snapshot has no {t})")
        report.diagnostics.append(Diag("info", "--target", f"options are checked against {how}; "
                                                           "a link's own -m EMULATION wins"))
    exe = eld if "/" in eld else shutil.which(eld)
    if not exe or not os.access(exe, os.X_OK):
        return
    have = eld_version(exe)
    if have and s.eld_version and have != s.eld_version:
        msg = (f"converting for `{s.eld_version}`, but {eld} reports `{have}`; regenerate "
               f"the option surface with `eldconv surface --eld {eld} -o surface.json` and "
               f"pass `--eld-surface surface.json`")
        report.diagnostics.append(Diag("warn", "eld version", msg))
        log.warn(msg)


RSP_MAX_BYTES = 1 << 20


def _convert_response_files(src: Path, dst: Path, linker: str, report: "ConversionReport", log: Log) -> None:
    """Convert response files the build files point at, when they are in the tree.

    `-Wl,@opts.rsp` holds raw linker arguments and `@flags.rsp` on a compiler
    line holds driver arguments; both are converted in place in DST. A
    reference that does not resolve to a checked-in file (usually one the
    build generates) stays an error.
    """
    from .rewrite import convert_driver_string, convert_raw_string
    done: dict = {}
    for d in list(report.diagnostics):
        if d.kind not in ("rsp-linker", "rsp-driver") or not d.file:
            continue
        ref = d.flag[1:]
        if "$" in ref or "{" in ref:
            continue   # built from a variable: cannot be resolved statically
        cands = [dst / Path(d.file).parent / ref, dst / ref] if not ref.startswith("/") else []
        target = next((c for c in cands if c.is_file()), None)
        if target is None:
            continue
        try:
            target.resolve().relative_to(dst.resolve())
        except ValueError:
            continue   # never edit outside the converted tree
        key = (target, d.kind)
        if key not in done:
            if target.stat().st_size > RSP_MAX_BYTES:
                continue
            text = read_build_file(target)
            fn = convert_raw_string if d.kind == "rsp-linker" else convert_driver_string
            out_lines, diags = [], []
            for ln in text.splitlines():
                new, dd = fn(ln, linker) if ln.strip() else (ln, [])
                out_lines.append(new)
                rel_t = str(target.relative_to(dst))
                for x in dd:
                    x.file = rel_t
                diags.extend(dd)
            new_text = "\n".join(out_lines) + ("\n" if text.endswith("\n") else "")
            if new_text != text:
                if target.is_symlink():
                    target.unlink()
                write_build_file(target, new_text)
                report.files_rewritten.append(str(target.relative_to(dst)))
            report.diagnostics.extend(diags)
            done[key] = True
            log.info(f"converted response file {target.relative_to(dst)}")
        d.level = "info"
        d.message = f"response file converted in place ({'raw linker' if d.kind == 'rsp-linker' else 'driver'} arguments)"


def _convert_linker_scripts(dst: Path, report: "ConversionReport", log: Log) -> None:
    """Rewrite the linker scripts in the converted tree where eld reads them differently."""
    for dirpath, dirnames, filenames in os.walk(dst):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath, name)
            # a symlink's target is visited itself when it is in the tree, and left alone if not
            if not name.endswith(SCRIPT_SUFFIXES) or path.is_symlink() or not path.is_file():
                continue
            rel = str(path.relative_to(dst))
            text = read_build_file(path)
            new, diags = rewrite_linker_script(text, rel)
            if new == text:
                continue
            write_build_file(path, new)
            report.files_rewritten.append(rel)
            report.diagnostics.extend(diags)
            for d in diags:
                log.diag(d.level, f"{rel}:{d.line}: {d.flag}: {d.message}")


def _apply_recipe(src: Path, dst: Path, report: "ConversionReport", log: Log) -> None:
    """A tree eldconv has a recipe for: its fixes, and what is still to be fetched."""
    recipe = recipes.detect(src)
    if recipe is None:
        return
    report.recipe = recipe["name"]
    changed, notes = recipes.apply_fixups(recipe, dst)
    report.files_rewritten += [f for f in changed if f not in report.files_rewritten]
    for note in notes:
        log.info(note)
        report.diagnostics.append(Diag("info", "recipe", "fixed, or it builds with no linker: " + note))
    lacking = recipes.missing_setup(recipe, src)
    if lacking:
        report.diagnostics.append(Diag(
            "warn", "recipe", f"parts of {recipe['title']} are not fetched, so some projects cannot be "
            "built; convert with --setup, or run: " + "; ".join(" ".join(c) for c in lacking)))


class ConversionError(ValueError):
    """The request cannot be carried out (bad paths, nothing to convert, ...)."""


# Characters that cannot be embedded in the generated shell shim and makefile.
_UNSAFE_PATH_CHARS = set('"$`\\\n\r\'')


def resolve_eld(eld: str) -> Tuple[str, Optional[str]]:
    """Absolute path for the ld.eld the shim will exec, plus a warning if any.

    A path (anything with a "/") is made absolute; a bare name is looked up on
    PATH. Either may legitimately not exist yet -- a tree can be converted on
    one machine and built on another (ELDCONV_ELD overrides it at build time)
    -- so a miss is a warning, not an error.
    """
    if not eld:
        raise ConversionError("--eld must not be empty")
    bad = _UNSAFE_PATH_CHARS & set(eld)
    if bad:
        raise ConversionError(f"--eld path contains characters the generated shell/make "
                              f"files cannot carry safely: {''.join(sorted(bad))!r}")
    if any(c.isspace() for c in eld):
        raise ConversionError("--eld path contains whitespace, which make cannot handle; "
                              "use a path (or symlink) without spaces")
    if "/" in eld or eld.startswith("~"):
        p = Path(eld).expanduser()
        p = p if p.is_absolute() else (Path.cwd() / p)
        p = Path(os.path.normpath(p))
        if not (p.is_file() and os.access(p, os.X_OK)):
            return str(p), f"{p} is not an executable file yet; links fail until it is (or set ELDCONV_ELD)"
        return str(p), None
    found = shutil.which(eld)
    if found:
        return str(Path(found).absolute()), None
    return eld, (f"`{eld}` is not on PATH here; the shim will look it up on PATH at build "
                 f"time (or set ELDCONV_ELD)")


def _replaceable(dst: Path) -> bool:
    """--force only ever deletes an empty directory or a previous eldconv output."""
    if not dst.is_dir() or dst.is_symlink():
        return False
    try:
        if not any(dst.iterdir()):
            return True
    except OSError:
        return False
    return (dst / REPORT_JSON).is_file()


def convert_project(src: Path, dst: Path, eld: str = "ld.eld", source_linker: Optional[str] = None,
                    original_toolchain: Optional[str] = None, extra_cmake_args: str = "",
                    force: bool = False, log: Log = NULL_LOG,
                    build_system: Optional[str] = None) -> "ConversionReport":
    """Write an eld-linked copy of `src` to `dst`.

    The copy is assembled in a temporary sibling directory and moved into place
    only once it is complete, so a failure (or Ctrl-C) never leaves a
    half-converted tree at `dst`.
    """
    src = Path(src).resolve()
    dst = Path(os.path.abspath(dst))
    dst = Path(os.path.realpath(dst.parent)) / dst.name   # a symlinked parent must not hide src/..
    if not src.is_dir():
        raise ConversionError(f"source {src} is not a directory")
    if any(c.isspace() for c in str(dst)):
        raise ConversionError(f"destination {dst} contains whitespace: the generated build files and "
                              "shim paths cannot be quoted reliably across make/CMake/ninja; "
                              "choose a path without spaces")
    if dst == src or src in dst.parents:
        raise ConversionError(f"destination {dst} must be outside the source tree {src}")
    if dst in src.parents:
        raise ConversionError(f"destination {dst} contains the source tree {src}")
    if dst.exists() or dst.is_symlink():
        if not force:
            raise FileExistsError(f"{dst} exists (use --force to replace)")
        if not _replaceable(dst):
            raise ConversionError(f"refusing to replace {dst}: it is not empty and not a previous "
                                  f"eldconv output (no {REPORT_JSON}); remove it yourself")
    eld_abs, eld_warning = resolve_eld(eld)
    dst.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dst.name}.eldconv-", dir=dst.parent))
    try:
        work.rmdir()   # copytree wants to create it
        report = _convert(src, work, dst, eld_abs, source_linker, original_toolchain,
                          extra_cmake_args, log, build_system)
        if eld_warning:
            report.diagnostics.insert(0, Diag("warn", "--eld", eld_warning))
            _write(work / REPORT_JSON, json.dumps(report.as_dict(), indent=2))
            _write(work / REPORT_MD, report.markdown())
        if dst.exists() or dst.is_symlink():
            shutil.rmtree(dst) if dst.is_dir() and not dst.is_symlink() else dst.unlink()
        os.replace(work, dst)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return report


def _convert(src: Path, dst: Path, final: Path, eld: str, source_linker: Optional[str],
             original_toolchain: Optional[str], extra_cmake_args: str, log: Log,
             build_system: Optional[str] = None) -> "ConversionReport":
    """The conversion proper. Files are written under `dst`; paths baked into
    the output (the shim location for GN/Ninja) use `final`."""
    info: BuildInfo = detect(src, source_linker, log=log, system=build_system)
    if info.linker == "eld":
        raise ConversionError("project already links with eld")
    if info.system == "unknown":
        raise ConversionError(f"no supported build files (CMake, Make, GN, Ninja, Meson, "
                              f"Autotools) found under {src}")

    log.step(f"copying {src} -> {final}")
    _copy_tree(src, dst, exclude_build_dirs=True)
    log.info("copied tree; excluded VCS and build-output directories")
    report = ConversionReport(str(src), str(final), eld, info.as_dict())
    _check_surface_version(eld, report, log)
    linker = info.linker if info.linker in ("bfd", "lld", "gold", "mold") else "bfd"
    if linker != info.linker:
        log.warn(f"source linker is {info.linker}; converting as bfd")
    log.step(f"rewriting build files (source linker: {linker})")
    noplugin = " -fno-use-linker-plugin" if info.toolchain == "gnu" else ""
    gcc_lto = info.toolchain == "gnu" and _uses_lto(info.files)
    if gcc_lto:
        report.diagnostics.append(Diag(
            "warn", "-flto",
            "GCC LTO: eld cannot load GCC's LTO plugin, so slim LTO objects would link "
            "with no code in them. The converted build compiles fat LTO objects "
            "(-ffat-lto-objects): it links correctly, but without link-time "
            "optimisation. Build with clang for LTO through eld."))
        log.warn("GCC LTO detected: compiling fat LTO objects (no link-time optimisation with eld)")
    # Absolute so it works from any GN out/ directory.
    gn_select = f"-B{final / SHIM_DIR}/{noplugin}"

    need_eld_mk = False
    rooted = any((src / n).is_file() for n in ENTRY_POINT_NAMES)
    if info.system == "make" and not rooted:
        report.diagnostics.append(Diag(
            "info", "makefiles", "none at the top of the tree, so each project makefile includes "
            "eld.mk; build and check one project directory at a time (`eldconv check DST/<dir>`)"))
    for f in info.files:
        rel = f.relative_to(src)
        target = dst / rel
        if not target.exists():
            continue
        text = read_build_file(target)
        was_symlink = target.is_symlink()
        kind = classify_file(f)
        if f.suffix == ".json":
            # CMakePresets.json: flags live inside JSON strings, so none of the
            # CMake command rewriting (or empty-argument removal) applies.
            new, diags = rewrite_cmake_presets_text(text, linker, str(rel))
        elif kind == "gn":
            new, diags = rewrite_gn_text(text, linker, str(rel), gn_select)
        elif kind == "ninja":
            # For a GN tree the ninja files are generated, so only the GN source
            # is given the selection; a standalone ninja tree gets it here.
            new, diags = rewrite_ninja_text(
                text, linker, str(rel), "" if info.system == "gn" else gn_select,
                "" if info.system == "gn" else str(final / SHIM_DIR / "ld"))
        elif kind == "cmake":
            if f.name == "CMakeCache.txt":
                new, diags = rewrite_cmake_cache_text(text, linker, str(rel))
            else:
                new, diags = rewrite_cmake_text(text, linker, str(rel))
        elif kind == "meson":
            new, diags = rewrite_meson_text(text, linker, str(rel))
            if info.system == "meson" and f.name == "meson.build":
                new, d2 = inject_selection(new, str(final / SHIM_DIR), str(rel))
                diags += d2
        elif kind == "autoconf":
            new, diags = rewrite_configure_ac(text, linker, str(rel))
        elif kind == "automake":
            new, diags = rewrite_automake(text, linker, str(rel))
        else:
            depth = len(rel.parts) - 1
            mk_rel = ("../" * depth) + MK_FILE
            probe, _ = rewrite_make_text(text, linker, str(rel), mk_rel, add_include=False)
            # Only a Make build gets eld.mk pulled into its entry points; in a
            # CMake/Meson/Autotools tree a stray Makefile is not how it builds,
            # unless it now runs $(ELD_SHIM_LD) itself.
            want = (needs_include(text, probe, depth, f.name, rooted) if info.system == "make"
                    else "$(ELD_SHIM_LD)" in probe)
            new, diags = rewrite_make_text(text, linker, str(rel), mk_rel, add_include=want)
            need_eld_mk = need_eld_mk or want
        report.diagnostics.extend(diags)
        for d in diags:
            loc = f"{d.file}:{d.line}: " if d.line else ""
            log.diag(d.level, f"{loc}{d.flag}: {d.message}")
        changed = new != text
        log.file_scanned(str(rel), changed, len(diags))
        if changed:
            if was_symlink:
                target.unlink()  # don't write through into the source tree
            write_build_file(target, new)
            report.files_rewritten.append(str(rel))

    _convert_response_files(src, dst, linker, report, log)
    _convert_linker_scripts(dst, report, log)
    _apply_recipe(src, dst, report, log)

    # build files that were copied but never scanned (they live under a directory
    # detect() skips, e.g. an in-tree build dir) still carry the old linker flags
    scanned = {f.relative_to(src) for f in info.files}
    generated_names = {MK_FILE, TOOLCHAIN_FILE, PROJECT_INCLUDE, REPORT_JSON, REPORT_MD, BUILD_SCRIPT}
    # One walk, not one per file: iter_build_files() is a full tree scan, so calling
    # it inside the loop is quadratic (hours on a tree the size of the kernel).
    copied_build_files = {f.relative_to(dst) for f in iter_build_files(dst, skip_build_dirs=False)}
    for rel in sorted(copied_build_files - scanned):
        if rel.name in generated_names or SHIM_DIR in rel.parts:
            continue
        if (dst / rel).is_symlink() and (dst / rel).resolve().is_relative_to(dst.resolve()):
            continue   # another name for a file of this tree, which is looked at under its own
        report.diagnostics.append(Diag("warn", str(rel),
                                       "build file in a skipped directory: copied unchanged, "
                                       "still selects the old linker", str(rel)))

    # gates that no flag translation can fix (linker-identity checks)
    log.step("scanning for linker-identity gates")
    obstacles = scan_obstacles(dst, [dst / r for r in sorted(copied_build_files)])
    for d in obstacles:
        log.diag(d.level, f"{d.file}:{d.line}: {d.flag}: {d.message}")
    if not obstacles:
        log.info("none found")
    report.diagnostics.extend(obstacles)

    # shim
    log.step("generating eld selection")
    log.info(f"shim: {final / SHIM_DIR}/ld -> {eld}")
    shim = dst / SHIM_DIR
    _write(shim / "ld", SHIM_LD.replace("@ELD@", eld).replace("@SHIM_DIR@", str(final / SHIM_DIR))
           .replace("@PYTHON@", sys.executable or "python3"), executable=True)
    _write(shim / STACK_HELPER, Path(execstack.__file__).read_text())
    for alias in ("ld.eld", "ld.bfd", "ld.lld", "ld.gold", "ld.mold", "mold"):
        p = shim / alias
        if not p.exists():
            os.symlink("ld", p)
    report.generated.append(f"{SHIM_DIR}/ld (+ aliases, {STACK_HELPER})")

    if info.system == "gn":
        _write(dst / ARGS_GN_FILE, ARGS_GN)
        _write(dst / BUILD_SCRIPT, BUILD_SH_GN.replace("@ELD@", eld)
               .replace("@ARGS@", ARGS_GN_FILE)
               .replace("@MARK@", ARGS_GN.split("\n", 1)[0]), executable=True)
        report.generated += [ARGS_GN_FILE, BUILD_SCRIPT]
    elif info.system == "ninja":
        # A standalone ninja tree has no configure step: the shim is already in
        # the link rules, so the script just runs ninja.
        ninja_dirs = sorted({str(f.relative_to(src).parent) for f in info.files
                             if f.name == "build.ninja"}) or ["."]
        _write(dst / BUILD_SCRIPT, BUILD_SH_NINJA.replace("@ELD@", eld)
               .replace("@DIR@", ninja_dirs[0]), executable=True)
        report.generated.append(BUILD_SCRIPT)
    elif info.system == "cmake":
        _write_cmake_selection(dst, eld, original_toolchain, noplugin, gcc_lto)
        _write(dst / BUILD_SCRIPT, BUILD_SH_CMAKE.replace("@ELD@", eld).replace("@TOOLCHAIN@", TOOLCHAIN_FILE)
               .replace("@EXTRA@", extra_cmake_args), executable=True)
        report.generated += [TOOLCHAIN_FILE, PROJECT_INCLUDE, BUILD_SCRIPT]
    elif info.system == "meson":
        _write(dst / BUILD_SCRIPT, BUILD_SH_MESON.replace("@ELD@", eld), executable=True)
        report.generated.append(BUILD_SCRIPT)
    elif info.system == "autotools":
        fat = ('CFLAGS="${CFLAGS--g -O2} -ffat-lto-objects" '
               'CXXFLAGS="${CXXFLAGS--g -O2} -ffat-lto-objects" ') if gcc_lto else ""
        _write(dst / BUILD_SCRIPT, BUILD_SH_AUTOTOOLS.replace("@ELD@", eld).replace("@SHIM@", SHIM_DIR)
               .replace("@NOPLUGIN@", noplugin).replace("@FATLTO@", fat)
               .replace("@PATCH@", PATCH_LIBTOOL_SH), executable=True)
        report.generated.append(BUILD_SCRIPT)
        # A checked-in ltmain.sh is what configure turns into ./libtool.
        for lt in sorted(dst.rglob("ltmain.sh")):
            if SHIM_DIR in lt.parts or not lt.is_file():
                continue
            text = read_build_file(lt)
            new = patch_libtool_text(text)
            if new != text:
                if lt.is_symlink():
                    lt.unlink()
                write_build_file(lt, new)
                rel = str(lt.relative_to(dst))
                report.files_rewritten.append(rel)
                report.diagnostics.append(Diag("info", "libtool", "lets -B<shim> through to "
                                               "shared-library links", rel))
    else:
        _write(dst / BUILD_SCRIPT, BUILD_SH_MAKE.replace("@ELD@", eld), executable=True)
        report.generated.append(BUILD_SCRIPT)
        need_eld_mk = True
        # a Make tree can hold CMake projects too, which eld.mk does not reach
        if any(f.name == "CMakeLists.txt" for f in info.files):
            _write_cmake_selection(dst, eld, original_toolchain, noplugin, gcc_lto)
            report.generated += [TOOLCHAIN_FILE, PROJECT_INCLUDE]
    if need_eld_mk:
        _write(dst / MK_FILE, ELD_MK.replace("@VERSION@", __version__).replace("@ELD@", eld)
               .replace("@SHIM@", SHIM_DIR).replace("@NOPLUGIN@", noplugin)
               .replace("@FATLTO_MK@", FATLTO_MK if gcc_lto else "")
               .replace("@COPY_RELOCS_MK@", COPY_RELOCS_MK)
               .replace("@COMPILER_PATH_MK@",
                        COMPILER_PATH_MK_KBUILD if (src / "scripts" / "Kbuild.include").exists()
                        else COMPILER_PATH_MK))
        report.generated.insert(0, MK_FILE)

    for g in report.generated:
        log.info(f"wrote {g}")
    _write(dst / REPORT_JSON, json.dumps(report.as_dict(), indent=2))
    _write(dst / REPORT_MD, report.markdown())
    report.generated += [REPORT_JSON, REPORT_MD]
    log.summary()
    log.step(f"done: {len(report.files_rewritten)} file(s) rewritten, "
             f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)")
    return report


def _write_cmake_selection(dst: Path, eld: str, original_toolchain: Optional[str], noplugin: str,
                           gcc_lto: bool) -> None:
    """The toolchain file and project-include hook that select eld for CMake."""
    orig_inc = f'include("{original_toolchain}")' if original_toolchain else ""
    tc = (TOOLCHAIN_CMAKE.replace("@VERSION@", __version__).replace("@ELD@", eld)
          .replace("@SHIM@", SHIM_DIR).replace("@PROJECT_INCLUDE@", PROJECT_INCLUDE)
          .replace("@ORIG_INCLUDE@", orig_inc).replace("@NOPLUGIN@", noplugin)
          .replace("@FATLTO@", "ON" if gcc_lto else "OFF"))
    _write(dst / TOOLCHAIN_FILE, tc)
    _write(dst / PROJECT_INCLUDE, PROJECT_INCLUDE_CMAKE)


def load_report(dst: Path) -> Optional[dict]:
    p = Path(dst) / REPORT_JSON
    if not p.exists():
        return None
    return json.loads(p.read_text())

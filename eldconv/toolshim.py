"""Stand-ins for compilers old build files name and this machine does not have.

`arm-elf-gcc` is today's `arm-none-eabi-gcc`. Old RISC-V makefiles expect a toolchain that
ships a C library and does not need `zicsr` spelled out; Debian's and Ubuntu's ships neither
unless told to use picolibc. The stand-ins go first on PATH for the eld build and for the
reference build alike, so the two differ only in the linker.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

TOOLS = ("gcc", "g++", "cpp", "ld", "as", "ar", "ranlib", "nm", "objcopy", "objdump", "readelf", "size", "strip")
ALIASES = {"arm-elf": "arm-none-eabi",
           "riscv32-unknown-elf": "riscv64-unknown-elf",
           "riscv-none-elf": "riscv64-unknown-elf"}

_RISCV = """#!/bin/bash
# eldconv stand-in for a RISC-V toolchain with a C library that implies zicsr and zifencei
a=()
for x in "$@"; do
  case $x in
    {drop}) ;;
    -march=rv*) case $x in *zicsr*) a+=("$x") ;; *) a+=("${{x}}{ext}") ;; esac ;;
    *) a+=("$x") ;;
  esac
done
exec {real} {specs} "${{a[@]}}"
"""


def _compiles(cc: str, source: str, *flags: str) -> bool:
    try:
        return subprocess.run([cc, *flags, "-x", "c", "-c", "-o", os.devnull, "-"], input=source,
                              capture_output=True, text=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _riscv_wrapper(real: str) -> Optional[str]:
    """The script that makes `real` behave as those makefiles expect, or None if it already does."""
    picolibc = not _compiles(real, "#include <string.h>\n") \
        and _compiles(real, "#include <string.h>\n", "--specs=picolibc.specs")
    csr = 'void f(void) { __asm__ volatile("csrr t0, mstatus; fence.i" ::: "t0"); }\n'
    extend = not _compiles(real, csr, "-march=rv32imac", "-mabi=ilp32") \
        and _compiles(real, csr, "-march=rv32imac_zicsr_zifencei", "-mabi=ilp32")
    if not (picolibc or extend):
        return None
    drop = ["-specs=eldconv-nothing"]
    if picolibc:   # picolibc has no nano or nosys variants, and the flag must not appear twice
        drop = ["-specs=*nano.specs|--specs=*nano.specs|-specs=*nosys.specs|--specs=*nosys.specs",
                "--specs=picolibc.specs|-specs=picolibc.specs"]
    return _RISCV.format(drop="|".join(drop), ext="_zicsr_zifencei" if extend else "",
                         real=shlex.quote(real), specs="--specs=picolibc.specs" if picolibc else "")


def make_stand_ins(dest: Path) -> List[str]:
    """Write the stand-ins this machine needs into `dest`; returns their names."""
    dest = Path(dest)
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    made: List[str] = []
    wrappers = {}
    for prefix in ("riscv64-unknown-elf", "riscv32-unknown-elf", "riscv-none-elf"):
        for tool in ("gcc", "g++"):
            name = f"{prefix}-{tool}"
            real = shutil.which(name) or shutil.which(f"{ALIASES.get(prefix, prefix)}-{tool}")
            if real:
                script = _riscv_wrapper(real)
                if script:
                    wrappers[name] = script
    for name, script in wrappers.items():
        (dest / name).write_text(script)
        (dest / name).chmod(0o755)
        made.append(name)
    for old, new in ALIASES.items():
        for tool in TOOLS:
            name = f"{old}-{tool}"
            real = shutil.which(f"{new}-{tool}")
            if name not in wrappers and real and not shutil.which(name):
                os.symlink(real, dest / name)
                made.append(name)
    return sorted(made)


def have(requirement: str) -> bool:
    """Is a project's requirement available: a program, `pkg-config:<module>`, or
    `header:<c++ compiler>:<header>`?"""
    if requirement.startswith("header:"):
        _, cxx, header = requirement.split(":", 2)
        try:
            return subprocess.run([cxx, "-x", "c++", "-E", "-o", os.devnull, "-"], input=f"#include <{header}>\n",
                                  capture_output=True, text=True, timeout=60).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    if requirement.startswith("pkg-config:"):
        if not shutil.which("pkg-config"):
            return False
        module = requirement.split(":", 1)[1]
        return subprocess.run(["pkg-config", "--exists", module], capture_output=True).returncode == 0
    return shutil.which(requirement) is not None

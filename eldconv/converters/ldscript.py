"""Linker scripts: where eld reads a script differently from GNU ld, say it so both agree.

Each rewrite keeps the meaning GNU ld gave the script (the reference build of `check` uses the
original one) and was checked against GNU ld 2.45 and eld 24.0:

* A file named by an input section pattern without wildcards is opened by GNU ld, as if it were
  on the command line. eld treats the name only as a pattern, so the common
  `/DISCARD/ : { libc.a ( * ) libm.a ( * ) libgcc.a ( * ) }` of a `-nostdlib` Cortex-M link
  leaves memcpy and friends undefined. `INPUT()` says it to both.
* `. = 0x400;` inside an output section is an offset from the section's start. eld takes it as
  an address, and the section gets a size near 2^64. `. = <start> + 0x400` is what was meant.
* `.data.start : { _data_lma = LOADADDR(.data.start); }`, an empty section that only records
  where the next one loads: with an orphan section after it, eld records the address from before
  the orphan and the startup code copies the wrong bytes. The next section's own LOADADDR does.
* Orphan `.bss.*` sections (`-fdata-sections` with a script that lists only `*(.bss)`): GNU ld
  puts them after `.bss`, eld after the sections that follow it, so `end` and the heap overlap
  them. An output section right after `.bss` collects them where GNU ld would.
* `MEMORY` regions without attributes: GNU ld places a section the script does not mention next
  to a similar one; eld only into a region whose `(rwx)` attributes allow it, and otherwise stops
  with "No memory region assigned". Attributes are added where every output section already names
  its region, so that they decide nothing for GNU ld. Likewise `rom (rxa)`: `a` matches anything
  allocated, so eld puts a writable section the script does not mention into ROM; `a` is removed.
* `.bss : { ... } >ram AT>rom`: a section with no contents takes no room in `rom` for GNU ld, but
  eld counts it, which can overflow the region. Its load region becomes its own.
* An `.eh_frame` the script does not mention: eld then wants room for the program headers, which a
  script starting at address 0 has not, and places it over `.data`'s load address after `AT(sym)`.
  (It wants the room for an output section of that name too.) It goes at the end of `.text`.

Only archives are named in INPUT(): naming one a second time changes nothing, whereas an object
named again would be defined twice.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

from ..mapping import Diag

SCRIPT_SUFFIXES = (".ld", ".lds", ".ld.S", ".lds.S", ".ld.in", ".lds.in")
MARK = "/* eldconv: GNU ld opens the libraries named above; eld needs them as inputs */"
START = "__eldconv_start_"
ORPHANS = ".bss.eldconv_orphans"

# `libc.a (` -- a file name followed by its section list. Wildcards, paths and
# `archive:member` are patterns only, to GNU ld as well.
_NAMED_RE = re.compile(r"(?<![\w.*?\[\]:/$+-])([A-Za-z_][\w.+-]*\.a)\s*\(")
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_INPUT_RE = re.compile(r"\b(?:INPUT|GROUP)\s*\(((?:[^()]|\([^()]*\))*)\)")
# `name [address] [(TYPE)] :` -- the header of an output section
_HEADER_RE = re.compile(r"(?<![\w.$/])(/DISCARD/|[A-Za-z_.$][\w.$-]*)\s*"
                        r"(?:(?:0[xX][0-9A-Fa-f]+|ALIGN\s*\([^()]*\)|\([A-Z]+\))\s*){0,3}:(?![=:])")
# what may follow an output section's closing brace
_TRAILER_RE = re.compile(r"(?:\s*(?:(?:AT\s*)?>\s*[\w.$]+|:\s*[\w.$]+(?=\s)|=\s*(?:0[xX])?[0-9A-Fa-f]+|,))*")
_ASSIGN_RE = re.compile(r"^\s*(?:PROVIDE(?:_HIDDEN)?\s*\(\s*|HIDDEN\s*\(\s*)?([A-Za-z_$][\w$.]*)\s*=(?!=)(.*)$",
                        re.S)
_DOT_RE = re.compile(r"(?<![\w.$])\.\s*=(?!=)\s*([^;{}]+?)\s*;")
_TOKEN_RE = re.compile(r"\s+|0[xX][0-9a-fA-F]+[KkMm]?|\d+[KkMm]?|([A-Za-z_$][\w$.]*)|<<|>>|[-+*/()&|~]")


@dataclass
class _Section:
    name: str
    start: int          # of the header
    body: int           # just after `{`
    close: int          # the `}`
    end: int            # after the trailer (`>region AT>lma :phdr =fill`)
    block: int          # where the enclosing SECTIONS { } closes


def _blank_comments(text: str) -> str:
    return _COMMENT_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)   # keeps offsets


def _closing(code: str, open_at: int) -> Optional[int]:
    depth = 0
    for i in range(open_at, len(code)):
        depth += {"{": 1, "}": -1}.get(code[i], 0)
        if depth == 0:
            return i
    return None


def _sections(code: str) -> List[_Section]:
    """The output sections of every SECTIONS block (OVERLAY members are left alone)."""
    found: List[_Section] = []
    for block in re.finditer(r"\bSECTIONS\s*\{", code):
        stop = _closing(code, block.end() - 1)
        if stop is None:
            continue
        pos = prev = block.end()
        while True:
            brace = code.find("{", pos, stop)
            if brace < 0:
                break
            close = _closing(code, brace)
            if close is None or close > stop:
                break
            headers = list(_HEADER_RE.finditer(code, prev, brace))
            trailer = _TRAILER_RE.match(code, close + 1)
            end = trailer.end() if trailer else close + 1
            if headers and not re.search(r"\bOVERLAY\b", code[prev:brace]):
                h = headers[-1]
                found.append(_Section(h.group(1), h.start(), brace + 1, close, end, stop))
            pos = prev = end
    return found


def _constants(code: str, sections: List[_Section]) -> Set[str]:
    """Symbols the script sets, outside output sections, to nothing but numbers."""
    outside = list(code)
    for s in sections:
        outside[s.body:s.close] = " " * (s.close - s.body)
    values: Dict[str, List[str]] = {}
    for stmt in re.split(r"[;{}]", "".join(outside)):
        m = _ASSIGN_RE.match(stmt)
        if m:
            expr = m.group(2).strip()
            if stmt.lstrip().startswith(("PROVIDE", "HIDDEN")):
                expr = expr[:-1] if expr.endswith(")") else expr
            values.setdefault(m.group(1), []).append(expr)
    known: Set[str] = set()
    while True:
        new = {n for n, exprs in values.items()
               if n not in known and all(_is_constant(e, known) for e in exprs)}
        if not new:
            return known
        known |= new


def _is_constant(expr: str, known: Set[str]) -> bool:
    pos = 0
    while pos < len(expr):
        m = _TOKEN_RE.match(expr, pos)
        if not m or (m.group(1) and m.group(1) not in known):
            return False
        pos = m.end()
    return bool(expr.strip())


def _line(code: str, pos: int) -> int:
    return code.count("\n", 0, pos) + 1


def _dot_edits(code: str, sections: List[_Section], file: str) -> Tuple[list, List[Diag]]:
    constants = _constants(code, sections)
    edits, diags, n = [], [], 0
    for s in sections:
        hits = [m for m in _DOT_RE.finditer(code, s.body, s.close) if _is_constant(m.group(1), constants)]
        if not hits or s.name == "/DISCARD/":
            continue
        n += 1
        sym = f"{START}{n}"
        edits.append((s.body, s.body, f" HIDDEN({sym} = .);"))
        for m in hits:
            edits.append((m.start(1), m.end(1), f"{sym} + ({m.group(1)})"))
            diags.append(Diag("info", f". = {m.group(1)}", f"in {s.name}: an offset from the section start "
                              "to GNU ld, an address to eld; written as start + offset",
                              file, _line(code, m.start())))
    return edits, diags


def _marker_edits(code: str, sections: List[_Section], file: str) -> Tuple[list, List[Diag]]:
    def marker(s: _Section) -> Optional[re.Match]:
        return re.compile(r"\s*([A-Za-z_$][\w$.]*)\s*=\s*LOADADDR\s*\(\s*" + re.escape(s.name)
                          + r"\s*\)\s*;\s*").fullmatch(code, s.body, s.close)

    def region(s: _Section) -> List[str]:
        return re.sub(r"\s", "", code[s.close + 1:s.end]).split("=")[0].rstrip(",").split(":")[0].split(">")

    edits, diags = [], []
    for s, after in zip(sections, sections[1:]):
        m = marker(s)
        if not m or after.block != s.block or marker(after) or region(s) != region(after) \
                or after.name == "/DISCARD/":
            continue
        edits.append((s.body, s.close, " "))
        edits.append((s.block, s.block, f"  {m.group(1)} = LOADADDR({after.name});\n"))
        diags.append(Diag("info", f"LOADADDR({s.name})", f"empty marker section: eld can record the "
                          f"address from before an orphan section; {m.group(1)} is now "
                          f"LOADADDR({after.name})", file, _line(code, m.start(1))))
    return edits, diags


def _orphan_edits(code: str, sections: List[_Section], file: str) -> Tuple[list, List[Diag]]:
    bss = next((s for s in sections if s.name == ".bss"), None)
    if bss is None or not any(s.block == bss.block and s.start > bss.start and s.name != "/DISCARD/"
                              for s in sections):
        return [], []
    # a pattern that already places .bss.foo (or any pattern of them elsewhere): leave it alone
    for s in sections:
        if re.search(r"(?<![\w.])\.bss(?:\.|\*)", code[s.body:s.close]) \
                or (s is bss and re.search(r"\(\s*[^()]*(?<![\w.])(?:\.\*|\*)(?=[\s)])[^()]*\)",
                                           code[s.body:s.close])):
            return [], []
    if not re.search(r"(?<![\w.])\.bss(?![\w.*])", code[bss.body:bss.close]):
        return [], []
    trailer = code[bss.close + 1:bss.end].strip().rstrip(",")
    vma = _vma_region(trailer)
    if vma:    # nothing to load here either: see _nobits_edits
        trailer = _AT_REGION_RE.sub(f"AT>{vma}", trailer)
    add = f"\n\n  {ORPHANS} : {{ *(.bss.*) }}{' ' + trailer if trailer else ''}"
    diag = Diag("info", ".bss.*", "not listed by .bss: GNU ld places these orphans right after it, eld "
                "after the sections that follow, which overlaps them with the heap; collected "
                f"in {ORPHANS}", file, _line(code, bss.start))
    return [(bss.end, bss.end, add)], [diag]


_MEMORY_RE = re.compile(r"\bMEMORY\s*\{")
_REGION_RE = re.compile(r"([A-Za-z_][\w.]*)(\s*\(([^()]*)\))?\s*:\s*(?:ORIGIN|org|o)\s*=")
_ALIAS_RE = re.compile(r"\bREGION_ALIAS\s*\(\s*\"?([\w.]+)\"?\s*,\s*([\w.]+)\s*\)")
_WRITABLE_RE = re.compile(r"\.(?:data|bss|noinit|tdata|tbss|heap|stack)\b|COMMON")
_NOBITS_NAME_RE = re.compile(r"\.(?:s?bss|tbss|noinit|stack|heap|gnu\.linkonce\.s?b)\b")
_INPUTS_RE = re.compile(r"\*[\w.]*\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)")
_AT_REGION_RE = re.compile(r"\bAT\s*>\s*([\w.]+)")


def _vma_region(trailer: str) -> Optional[str]:
    m = re.search(r">\s*([\w.]+)", _AT_REGION_RE.sub("", trailer))
    return m.group(1) if m else None


def _nobits_edits(code: str, sections: List[_Section], file: str) -> Tuple[list, List[Diag]]:
    edits, diags = [], []
    for s in sections:
        trailer = code[s.close + 1:s.end]
        at, vma = _AT_REGION_RE.search(trailer), _vma_region(trailer)
        if not (at and vma and at.group(1) != vma and _NOBITS_NAME_RE.match(s.name)):
            continue
        inputs = [w for m in _INPUTS_RE.finditer(code, s.body, s.close)
                  for w in re.split(r"[\s,]+", m.group(1)) if w]
        if not all(w == "COMMON" or w.startswith(".scommon") or _NOBITS_NAME_RE.match(w) for w in inputs):
            continue        # it loads something: a .data pattern, say
        edits.append((s.close + 1 + at.start(1), s.close + 1 + at.end(1), vma))
        used = re.search(r"LOADADDR\s*\(\s*" + re.escape(s.name) + r"\s*\)", code)
        diags.append(Diag("warn" if used else "info", f"{s.name} AT>{at.group(1)}",
                          f"holds nothing to load, yet eld counts it against {at.group(1)}; now AT>{vma}"
                          + (f" (LOADADDR({s.name}), which the script uses, is now its address in {vma})"
                             if used else ""), file, _line(code, s.start)))
    return edits, diags


def _region_edits(code: str, sections: List[_Section], file: str) -> Tuple[list, List[Diag]]:
    block = _MEMORY_RE.search(code)
    stop = _closing(code, block.end() - 1) if block else None
    if stop is None:
        return [], []
    regions = list(_REGION_RE.finditer(code, block.end(), stop))
    bare = [r for r in regions if not r.group(2)]
    attrs = {r: r.group(3).lower() for r in regions if r.group(2)}
    read_only = len(regions) == 1 and not bare and "w" not in attrs[regions[0]]
    # `a` on a region that is not writable, next to one that is
    greedy = [r for r, a in attrs.items() if "a" in a and "w" not in a and "!" not in a] \
        if any("w" in a for a in attrs.values()) else []
    if not (bare or read_only or greedy):
        return [], []
    aliases = dict(_ALIAS_RE.findall(code))
    writable: Set[str] = set()
    for s in sections:
        if s.name == "/DISCARD/":
            continue
        vma = _vma_region(code[s.close + 1:s.end])
        if vma is None:
            if re.search(r"\s0\s*(?:\([A-Z]+\))?\s*:", code[s.start:s.body]):
                continue        # `.debug_info 0 :` is not loaded, so takes no region anyway
            return [], []       # GNU ld would choose a region for it by these attributes
        if _WRITABLE_RE.search(s.name) or _WRITABLE_RE.search(code[s.body:s.close]):
            writable.add(aliases.get(vma, vma))
    edits = []
    if read_only:
        a, b = regions[0].span(2)
        edits.append((a, b, "(rwx)"))
    for r in bare:
        edits.append((r.end(1), r.end(1), " (rwx)" if r.group(1) in writable else " (rx)"))
    for r in greedy:
        a, b = r.span(3)
        edits.append((a, b, re.sub("[aA]", "", r.group(3))))
    names = [r.group(1) for r in (bare or greedy or regions)]
    diag = Diag("info", "MEMORY", f"attributes of region(s) {', '.join(names)} changed: eld places sections "
                "the script does not mention into the first region whose attributes allow them", file,
                _line(code, block.start()))
    return edits, [diag]


def _eh_frame_edits(code: str, sections: List[_Section], file: str) -> Tuple[list, List[Diag]]:
    if "eh_frame" in code:
        return [], []
    text = next((s for s in sections if s.name == ".text" and _vma_region(code[s.close + 1:s.end])), None)
    if text is None:
        return [], []
    region = _vma_region(code[text.close + 1:text.end])
    at_zero = re.search(r"(?<![\w.])" + re.escape(region)
                        + r"(?:\s*\([^()]*\))?\s*:\s*(?:ORIGIN|org|o)\s*=\s*(?:0[xX])?0+\s*[,\n]", code)
    loads_at = any(re.search(r"\bAT\s*\(", code[s.start:s.body]) for s in sections if s.block == text.block)
    if not (at_zero or loads_at):
        return [], []
    nl = "\n" if "\n" in code[text.body:text.close] else " "
    add = f"  KEEP(*(.eh_frame)){nl}  "
    diag = Diag("info", ".eh_frame", "not placed by the script: eld then needs room for the program headers "
                "and can put it over .data's load address; now at the end of .text", file,
                _line(code, text.start))
    return [(text.close, text.close, add)], [diag]


def rewrite_linker_script(text: str, file: str = "script.ld") -> Tuple[str, List[Diag]]:
    """The script, saying in eld's terms what it said to GNU ld."""
    if MARK in text or START in text or ORPHANS in text:
        return text, []     # rewritten before
    code = _blank_comments(text)
    sections = _sections(code)
    edits: list = []
    diags: List[Diag] = []
    for find in (_dot_edits, _marker_edits, _orphan_edits, _nobits_edits, _region_edits,
                 _eh_frame_edits):
        e, d = find(code, sections, file)
        edits += e
        diags += d

    listed = {w for m in _INPUT_RE.finditer(code) for w in re.split(r"[\s,()]+", m.group(1))}
    named: Dict[str, int] = {}
    for m in _NAMED_RE.finditer(code):
        if m.group(1) not in listed:
            named.setdefault(m.group(1), _line(code, m.start()))

    nl = "\r\n" if "\r\n" in text else "\n"
    new = text
    # from the end, so that earlier offsets stay true
    for start, end, repl in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        new = new[:start] + repl.replace("\n", nl) + new[end:]
    if named:
        new += ("" if new.endswith("\n") else nl) + nl + MARK + nl + f"INPUT({' '.join(named)}){nl}"
        diags += [Diag("info", name, "named by a section pattern: GNU ld opens it as an input, eld does "
                                     "not, so INPUT() now names it", file, line)
                  for name, line in named.items()]
    return new, diags

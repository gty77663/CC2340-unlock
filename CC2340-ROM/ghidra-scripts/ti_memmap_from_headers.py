#!/usr/bin/env jython
# -*- coding: utf-8 -*-
# ti_memmap_from_headers.py
#
# Ghidra script (Jython) that builds a CC23x0 peripheral memory map from TI's
# driverlib register headers (hw_*.h), the way the SVD-Loader plugin does from
# an .svd -- except TI ships no SVD, only these C headers.
#
# For every peripheral in hw_memmap.h it:
#   * creates an uninitialized, volatile R/W memory block at the base address,
#   * labels every register (PREFIX_REG) at base+offset,
#   * puts the register description + decoded bitfields in a plate comment,
#   * (best effort) lays a dword data item at each register.
#
# It PARSES ONLY. Nothing is fetched. Point it at a directory of hw_*.h files
# (e.g. source/ti/devices/cc23x0r5/inc/, or the bundled ghidra/ti_headers/).
#
# Run from Ghidra: Script Manager -> add this script's folder -> run it with the
# target program open. The GhidraScript framework wraps the run in one undoable
# transaction, so a single Undo reverts everything if you don't like the result.
#
# @category CC23x0
# @menupath Tools.CC23x0.Build memory map from TI headers

import os
import re

from ghidra.program.model.symbol import SourceType
from ghidra.program.model.listing import CodeUnit
from ghidra.program.model.data import UnsignedIntegerDataType

# ---------------------------------------------------------------------------
# Config. Leave HEADER_DIR = None to be prompted; or hard-code a path string.
# ---------------------------------------------------------------------------
HEADER_DIR = None          # e.g. "/path/to/cc23x0r5/inc"
SKIP_ADDR_AT_OR_ABOVE = 0xE0000000   # ARM Cortex-M core/SCS space: let Ghidra's
                                     # own ARM model own it; these overlap badly.
DEFAULT_PERIPH_SIZE = 0x1000         # used when hw_memmap.h gives no _SIZE and
                                     # there is no tighter gap to the next base.
MAKE_DATA = True           # also drop an undefined-dword at each register addr

# ---------------------------------------------------------------------------
# Header grammar (see any hw_*.h):
#   base:    #define <NAME>_BASE   0x........U   // <module>
#   size:    #define <NAME>_SIZE   0x........U
#   regoff:  #define <PREFIX>_O_<REG>   0x........U     (preceded by // <desc>)
#   field:   // Field:   [hi:lo] NAME   (inside a "// Register: <PREFIX>_O_<REG>")
# ---------------------------------------------------------------------------
RE_BASE  = re.compile(r'^\s*#define\s+(\w+)_BASE\s+(0x[0-9A-Fa-f]+)U?\s*(?://\s*(.*))?$')
RE_SIZE  = re.compile(r'^\s*#define\s+(\w+)_SIZE\s+(0x[0-9A-Fa-f]+)U?')
RE_OFF   = re.compile(r'^\s*#define\s+(\w+)_O_(\w+)\s+(0x[0-9A-Fa-f]+)U?')
RE_CMT   = re.compile(r'^\s*//\s?(.*)$')
RE_REGHDR= re.compile(r'^\s*//\s*Register:\s+(\w+)_O_(\w+)\s*$')
RE_FIELD = re.compile(r'^\s*//\s*Field:\s*\[\s*(\d+)\s*(?::\s*(\d+)\s*)?\]\s+(\w+)')

SEPARATOR = re.compile(r'^\s*//[\*\s]*$')   # // , //****, blank-ish comment lines


def read(path):
    f = open(path, 'rb')
    try:
        return f.read().decode('utf-8', 'replace')
    finally:
        f.close()


def parse_memmap(text):
    """Return ordered list of (name, base_int, size_or_None, module_comment)."""
    bases, sizes = [], {}
    for line in text.splitlines():
        m = RE_SIZE.match(line)
        if m:
            sizes[m.group(1)] = int(m.group(2), 16)
            continue
        m = RE_BASE.match(line)
        if m:
            name = m.group(1)
            bases.append([name, int(m.group(2), 16), None,
                          (m.group(3) or '').strip()])
    for b in bases:
        if b[0] in sizes:
            b[2] = sizes[b[0]]
    bases.sort(key=lambda b: b[1])
    return bases


def parse_peripheral(text):
    """Parse one hw_*.h. Return {prefix: {'regs':[(reg,off,desc)],
    'fields':{reg:[(hi,lo,name)]}, 'maxoff':int}}."""
    groups = {}

    # Pass 1: register offsets + the description comment just above each.
    last_cmt = None
    for line in text.splitlines():
        m = RE_OFF.match(line)
        if m:
            prefix, reg, off = m.group(1), m.group(2), int(m.group(3), 16)
            g = groups.setdefault(prefix, {'regs': [], 'fields': {}, 'maxoff': 0})
            g['regs'].append((reg, off, last_cmt or ''))
            g['maxoff'] = max(g['maxoff'], off)
            last_cmt = None
            continue
        cm = RE_CMT.match(line)
        if cm and not SEPARATOR.match(line):
            txt = cm.group(1).strip()
            # ignore section banners / "Register:" headers as reg descriptions
            if txt and not txt.startswith('Register:') and not txt.startswith('Field:'):
                last_cmt = txt
        elif line.strip() == '' or SEPARATOR.match(line):
            pass
        else:
            last_cmt = None

    # Pass 2: fields, grouped under the current "// Register:" header.
    cur = None   # (prefix, reg)
    for line in text.splitlines():
        rh = RE_REGHDR.match(line)
        if rh:
            cur = (rh.group(1), rh.group(2))
            continue
        fm = RE_FIELD.match(line)
        if fm and cur:
            prefix, reg = cur
            hi = int(fm.group(1))
            lo = int(fm.group(2)) if fm.group(2) is not None else hi
            name = fm.group(3)
            g = groups.get(prefix)
            if g is not None:
                g['fields'].setdefault(reg, []).append((hi, lo, name))
    return groups


def fmt_fields(fields):
    parts = []
    for hi, lo, name in fields:
        bits = "[%d]" % hi if hi == lo else "[%d:%d]" % (hi, lo)
        parts.append("%s %s" % (bits, name))
    return "  ".join(parts)


def resolve_prefix(name, module_cmt, available):
    """Map a hw_memmap NAME_BASE to a register-group prefix."""
    cands = []
    if module_cmt:
        cands.append(module_cmt.strip())
    cands.append(name)
    cands.append(re.sub(r'\d+$', '', name))   # SPI0->SPI, UART0->UART, LGPT0->LGPT
    for c in cands:
        if c in available:
            return c
    return None


def main():
    hdr_dir = HEADER_DIR
    if not hdr_dir:
        d = askDirectory("Select directory containing hw_*.h headers", "Choose")
        hdr_dir = d.getAbsolutePath()

    files = [f for f in os.listdir(hdr_dir)
             if f.startswith('hw_') and f.endswith('.h')]
    mmp = os.path.join(hdr_dir, 'hw_memmap.h')
    if not os.path.exists(mmp):
        println("ERROR: hw_memmap.h not found in %s" % hdr_dir)
        return

    bases = parse_memmap(read(mmp))

    # Build register groups from every peripheral header.
    groups = {}
    skip = set(['hw_memmap.h', 'hw_memmap_common.h', 'hw_types.h',
                'hw_platform.h', 'hw_ints.h', 'asmdefs.h', 'hw_device.h'])
    for f in files:
        if f in skip:
            continue
        try:
            g = parse_peripheral(read(os.path.join(hdr_dir, f)))
        except Exception, e:
            println("  warn: parse failed for %s: %s" % (f, e))
            continue
        for prefix, data in g.items():
            if prefix in groups:
                # merge (e.g. a prefix split across files)
                groups[prefix]['regs'].extend(data['regs'])
                groups[prefix]['fields'].update(data['fields'])
                groups[prefix]['maxoff'] = max(groups[prefix]['maxoff'],
                                               data['maxoff'])
            else:
                groups[prefix] = data

    mem = currentProgram.getMemory()
    space = currentProgram.getAddressFactory().getDefaultAddressSpace()
    symtab = currentProgram.getSymbolTable()
    listing = currentProgram.getListing()

    n_blocks = n_regs = n_skipped = 0

    for i, (name, base, size, mcmt) in enumerate(bases):
        if base >= SKIP_ADDR_AT_OR_ABOVE:
            continue
        prefix = resolve_prefix(name, mcmt, groups)
        grp = groups.get(prefix) if prefix else None

        # gap to the next base (bases are sorted)
        nxt = bases[i + 1][1] if i + 1 < len(bases) else base + DEFAULT_PERIPH_SIZE
        gap = nxt - base

        # desired size: explicit _SIZE, else cover all registers, else default
        want = size
        if want is None:
            want = (grp['maxoff'] + 4) if grp else DEFAULT_PERIPH_SIZE
            want = max(want, DEFAULT_PERIPH_SIZE)
        length = min(want, gap) if gap > 0 else want
        if length <= 0:
            continue

        start = space.getAddress(base)
        end = space.getAddress(base + length - 1)

        if mem.intersects(start, end):
            println("skip  %-14s @ 0x%08X (overlaps existing block)" % (name, base))
            n_skipped += 1
            # still try to label registers that fall inside an existing block
        else:
            try:
                blk = mem.createUninitializedBlock(name, start, length, False)
                blk.setRead(True); blk.setWrite(True); blk.setExecute(False)
                blk.setVolatile(True)
                blk.setComment("%s  base=0x%08X%s" %
                               (name, base, ("  (%s)" % mcmt if mcmt else "")))
                n_blocks += 1
                println("block %-14s @ 0x%08X  size=0x%X  regs=%s" %
                        (name, base, length, (len(grp['regs']) if grp else 0)))
            except Exception, e:
                println("ERROR creating block %s @ 0x%08X: %s" % (name, base, e))
                continue

        if not grp:
            continue

        for reg, off, desc in grp['regs']:
            if off >= length:
                continue   # register sits past the block we could create
            addr = space.getAddress(base + off)
            label = "%s_%s" % (prefix, reg)
            try:
                symtab.createLabel(addr, label, SourceType.USER_DEFINED)
            except Exception:
                pass
            cmt = "%s  (+0x%X)" % (reg, off)
            if desc:
                cmt += "\n%s" % desc
            flds = grp['fields'].get(reg)
            if flds:
                cmt += "\n" + fmt_fields(flds)
            try:
                listing.setComment(addr, CodeUnit.PLATE_COMMENT, cmt)
            except Exception:
                pass
            if MAKE_DATA:
                try:
                    if listing.getDataAt(addr) is None or \
                       not listing.getDataAt(addr).isDefined():
                        listing.createData(addr, UnsignedIntegerDataType.dataType)
                except Exception:
                    pass
            n_regs += 1

    println("")
    println("Done. created %d blocks, labelled %d registers, skipped %d "
            "overlapping bases." % (n_blocks, n_regs, n_skipped))
    println("Peripheral prefixes parsed: %s" %
            ", ".join(sorted(groups.keys())))


main()

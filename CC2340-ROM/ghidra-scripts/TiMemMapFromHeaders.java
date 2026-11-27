// Build a CC23x0 peripheral memory map in Ghidra from TI's driverlib register
// headers (hw_*.h), the way the SVD-Loader plugin does from an .svd -- except TI
// ships no SVD for CC23x0, only these C headers.
//
// For every peripheral in hw_memmap.h it:
//   * creates an uninitialized, volatile R/W memory block at the base address,
//   * labels every register (PREFIX_REG) at base+offset,
//   * puts the register description + decoded bitfields in a plate comment,
//   * (best effort) lays an undefined dword at each register.
//
// Parses only -- fetches nothing. Point it at a directory of hw_*.h files
// (e.g. source/ti/devices/cc23x0r5/inc/, or the bundled ghidra/ti_headers/).
//
// This is the Java version (runs in any Ghidra; needs no PyGhidra/Jython).
// Script Manager runs it inside one transaction, so a single Undo reverts it.
//
//@category CC23x0
//@menupath Tools.CC23x0.Build memory map from TI headers

import ghidra.app.script.GhidraScript;
import ghidra.program.model.address.Address;
import ghidra.program.model.address.AddressSpace;
import ghidra.program.model.mem.Memory;
import ghidra.program.model.mem.MemoryBlock;
import ghidra.program.model.symbol.SourceType;
import ghidra.program.model.symbol.SymbolTable;
import ghidra.program.model.listing.Listing;
import ghidra.program.model.listing.CommentType;
import ghidra.program.model.listing.Data;
import ghidra.program.model.data.UnsignedIntegerDataType;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeSet;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class TiMemMapFromHeaders extends GhidraScript {

    // -------- config (leave HEADER_DIR null to be prompted) --------
    static final String  HEADER_DIR            = null;
    static final long    SKIP_ADDR_AT_OR_ABOVE = 0xE0000000L; // ARM core/SCS space
    static final long    DEFAULT_PERIPH_SIZE   = 0x1000L;
    static final boolean MAKE_DATA             = true;

    // -------- TI header grammar --------
    static final Pattern RE_BASE   = Pattern.compile(
        "^\\s*#define\\s+(\\w+)_BASE\\s+(0x[0-9A-Fa-f]+)U?\\s*(?://\\s*(.*))?$");
    static final Pattern RE_SIZE   = Pattern.compile(
        "^\\s*#define\\s+(\\w+)_SIZE\\s+(0x[0-9A-Fa-f]+)U?");
    static final Pattern RE_OFF    = Pattern.compile(
        "^\\s*#define\\s+(\\w+)_O_(\\w+)\\s+(0x[0-9A-Fa-f]+)U?");
    static final Pattern RE_CMT    = Pattern.compile("^\\s*//\\s?(.*)$");
    static final Pattern RE_REGHDR = Pattern.compile(
        "^\\s*//\\s*Register:\\s+(\\w+)_O_(\\w+)\\s*$");
    static final Pattern RE_FIELD  = Pattern.compile(
        "^\\s*//\\s*Field:\\s*\\[\\s*(\\d+)\\s*(?::\\s*(\\d+)\\s*)?\\]\\s+(\\w+)");
    static final Pattern RE_SEP    = Pattern.compile("^\\s*//[\\*\\s]*$");
    static final Pattern RE_TRAILDIGITS = Pattern.compile("\\d+$");

    static class Base {
        String name; long base; long size = -1; String mcmt;
        Base(String n, long b, String c) { name = n; base = b; mcmt = c; }
    }
    static class Reg {
        String name; long off; String desc;
        List<String> fields = new ArrayList<String>();
        Reg(String n, long o, String d) { name = n; off = o; desc = d; }
    }
    static class Group {
        List<Reg> regs = new ArrayList<Reg>();
        Map<String, Reg> byName = new HashMap<String, Reg>();
        long maxoff = 0;
    }

    private List<String> readLines(File f) throws Exception {
        List<String> out = new ArrayList<String>();
        BufferedReader r = new BufferedReader(
            new InputStreamReader(new FileInputStream(f), StandardCharsets.ISO_8859_1));
        try {
            String line;
            while ((line = r.readLine()) != null) out.add(line);
        } finally {
            r.close();
        }
        return out;
    }

    private List<Base> parseMemmap(File f) throws Exception {
        List<Base> bases = new ArrayList<Base>();
        Map<String, Long> sizes = new HashMap<String, Long>();
        for (String line : readLines(f)) {
            Matcher ms = RE_SIZE.matcher(line);
            if (ms.find()) { sizes.put(ms.group(1), Long.parseLong(ms.group(2).substring(2), 16)); continue; }
            Matcher mb = RE_BASE.matcher(line);
            if (mb.find()) {
                String c = mb.group(3) == null ? "" : mb.group(3).trim();
                bases.add(new Base(mb.group(1), Long.parseLong(mb.group(2).substring(2), 16), c));
            }
        }
        for (Base b : bases) if (sizes.containsKey(b.name)) b.size = sizes.get(b.name);
        Collections.sort(bases, new Comparator<Base>() {
            public int compare(Base a, Base b) { return Long.compare(a.base, b.base); }
        });
        return bases;
    }

    private Map<String, Group> parsePeripheral(List<String> lines) {
        Map<String, Group> groups = new LinkedHashMap<String, Group>();

        // Pass 1: register offsets + the description comment just above each.
        String last = null;
        for (String line : lines) {
            Matcher mo = RE_OFF.matcher(line);
            if (mo.find()) {
                String prefix = mo.group(1), reg = mo.group(2);
                long off = Long.parseLong(mo.group(3).substring(2), 16);
                Group g = groups.get(prefix);
                if (g == null) { g = new Group(); groups.put(prefix, g); }
                Reg rg = new Reg(reg, off, last == null ? "" : last);
                g.regs.add(rg);
                g.byName.put(reg, rg);
                if (off > g.maxoff) g.maxoff = off;
                last = null;
                continue;
            }
            Matcher mc = RE_CMT.matcher(line);
            boolean sep = RE_SEP.matcher(line).find();
            if (mc.find() && !sep) {
                String t = mc.group(1).trim();
                if (!t.isEmpty() && !t.startsWith("Register:") && !t.startsWith("Field:")) last = t;
            } else if (line.trim().isEmpty() || sep) {
                // keep last
            } else {
                last = null;
            }
        }

        // Pass 2: fields, grouped under the current "// Register:" header.
        String curPrefix = null, curReg = null;
        for (String line : lines) {
            Matcher rh = RE_REGHDR.matcher(line);
            if (rh.find()) { curPrefix = rh.group(1); curReg = rh.group(2); continue; }
            Matcher fm = RE_FIELD.matcher(line);
            if (fm.find() && curPrefix != null) {
                int hi = Integer.parseInt(fm.group(1));
                int lo = fm.group(2) != null ? Integer.parseInt(fm.group(2)) : hi;
                String name = fm.group(3);
                Group g = groups.get(curPrefix);
                if (g != null) {
                    Reg rg = g.byName.get(curReg);
                    if (rg != null) {
                        rg.fields.add((hi == lo ? ("[" + hi + "]") : ("[" + hi + ":" + lo + "]")) + " " + name);
                    }
                }
            }
        }
        return groups;
    }

    private String resolvePrefix(String name, String mcmt, Map<String, Group> groups) {
        List<String> cands = new ArrayList<String>();
        if (mcmt != null && !mcmt.isEmpty()) cands.add(mcmt.trim());
        cands.add(name);
        cands.add(RE_TRAILDIGITS.matcher(name).replaceAll("")); // SPI0->SPI, LGPT0->LGPT
        for (String c : cands) if (groups.containsKey(c)) return c;
        return null;
    }

    public void run() throws Exception {
        File dir = (HEADER_DIR != null) ? new File(HEADER_DIR)
                 : askDirectory("Select directory containing hw_*.h headers", "Choose");

        File mmp = new File(dir, "hw_memmap.h");
        if (!mmp.exists()) { println("ERROR: hw_memmap.h not found in " + dir); return; }

        List<Base> bases = parseMemmap(mmp);

        // Build register groups from every peripheral header.
        Map<String, Group> groups = new LinkedHashMap<String, Group>();
        TreeSet<String> skip = new TreeSet<String>();
        for (String s : new String[]{"hw_memmap.h","hw_memmap_common.h","hw_types.h",
                "hw_platform.h","hw_ints.h","asmdefs.h","hw_device.h"}) skip.add(s);

        File[] files = dir.listFiles();
        if (files == null) { println("ERROR: cannot list " + dir); return; }
        for (File f : files) {
            String fn = f.getName();
            if (!(fn.startsWith("hw_") && fn.endsWith(".h")) || skip.contains(fn)) continue;
            Map<String, Group> g;
            try { g = parsePeripheral(readLines(f)); }
            catch (Exception e) { println("  warn: parse failed for " + fn + ": " + e); continue; }
            for (Map.Entry<String, Group> e : g.entrySet()) {
                Group dst = groups.get(e.getKey());
                if (dst == null) { groups.put(e.getKey(), e.getValue()); }
                else {
                    dst.regs.addAll(e.getValue().regs);
                    dst.byName.putAll(e.getValue().byName);
                    dst.maxoff = Math.max(dst.maxoff, e.getValue().maxoff);
                }
            }
        }

        Memory mem = currentProgram.getMemory();
        AddressSpace space = currentProgram.getAddressFactory().getDefaultAddressSpace();
        SymbolTable symtab = currentProgram.getSymbolTable();
        Listing listing = currentProgram.getListing();

        int nBlocks = 0, nRegs = 0, nSkipped = 0, nAnnotated = 0;

        for (int i = 0; i < bases.size(); i++) {
            Base b = bases.get(i);
            if (Long.compareUnsigned(b.base, SKIP_ADDR_AT_OR_ABOVE) >= 0) continue;

            String prefix = resolvePrefix(b.name, b.mcmt, groups);
            Group grp = (prefix != null) ? groups.get(prefix) : null;

            long nxt = (i + 1 < bases.size()) ? bases.get(i + 1).base : b.base + DEFAULT_PERIPH_SIZE;
            long gap = nxt - b.base;

            long want = b.size;
            if (want < 0) {
                want = (grp != null) ? (grp.maxoff + 4) : DEFAULT_PERIPH_SIZE;
                if (want < DEFAULT_PERIPH_SIZE) want = DEFAULT_PERIPH_SIZE;
            }
            long length = (gap > 0) ? Math.min(want, gap) : want;
            if (length <= 0) continue;

            Address start = space.getAddress(b.base);
            Address end = space.getAddress(b.base + length - 1);

            // If a block already exists starting at this base (e.g. user pre-created
            // an initialized FCFG block from a chip dump), keep it and just annotate.
            // A different overlap -- unrelated block that happens to intersect -- is
            // still refused, to avoid scribbling labels into the wrong peripheral.
            MemoryBlock existing = mem.getBlock(start);
            boolean sameBase = existing != null && existing.getStart().getOffset() == b.base;
            boolean overlaps = mem.intersects(start, end);

            if (overlaps && !sameBase) {
                println(String.format("skip  %-14s @ 0x%08X (overlaps existing block %s)",
                        b.name, b.base, existing != null ? existing.getName() : "?"));
                nSkipped++;
            } else if (sameBase) {
                // Use the existing block's real size as the authoritative extent
                // so registers beyond it are skipped and registers inside it are
                // all considered.
                length = existing.getSize();
                // Refresh the block comment from the header, but leave permissions,
                // volatile and initialized state alone -- those belong to whoever
                // created the block (a chip-dump FCFG is not volatile MMIO).
                try {
                    existing.setComment(String.format("%s  base=0x%08X%s", b.name, b.base,
                            (b.mcmt != null && !b.mcmt.isEmpty()) ? ("  (" + b.mcmt + ")") : ""));
                } catch (Exception e) { /* ignore */ }
                nAnnotated++;
                println(String.format("annot %-14s @ 0x%08X  size=0x%X  regs=%d  "
                        + "(existing %s block \"%s\")",
                        b.name, b.base, length, grp != null ? grp.regs.size() : 0,
                        existing.isInitialized() ? "init" : "uninit", existing.getName()));
            } else {
                try {
                    MemoryBlock blk = mem.createUninitializedBlock(b.name, start, length, false);
                    blk.setRead(true); blk.setWrite(true); blk.setExecute(false);
                    blk.setVolatile(true);
                    blk.setComment(String.format("%s  base=0x%08X%s", b.name, b.base,
                            (b.mcmt != null && !b.mcmt.isEmpty()) ? ("  (" + b.mcmt + ")") : ""));
                    nBlocks++;
                    println(String.format("block %-14s @ 0x%08X  size=0x%X  regs=%d",
                            b.name, b.base, length, grp != null ? grp.regs.size() : 0));
                } catch (Exception e) {
                    println(String.format("ERROR creating block %s @ 0x%08X: %s", b.name, b.base, e));
                    continue;
                }
            }

            if (grp == null) continue;

            for (Reg rg : grp.regs) {
                if (rg.off >= length) continue;
                Address addr = space.getAddress(b.base + rg.off);
                String label = prefix + "_" + rg.name;
                try { symtab.createLabel(addr, label, SourceType.USER_DEFINED); } catch (Exception e) {}

                StringBuilder cmt = new StringBuilder();
                cmt.append(rg.name).append(String.format("  (+0x%X)", rg.off));
                if (rg.desc != null && !rg.desc.isEmpty()) cmt.append("\n").append(rg.desc);
                if (!rg.fields.isEmpty()) {
                    cmt.append("\n");
                    for (int k = 0; k < rg.fields.size(); k++) {
                        if (k > 0) cmt.append("  ");
                        cmt.append(rg.fields.get(k));
                    }
                }
                try { listing.setComment(addr, CommentType.PLATE, cmt.toString()); } catch (Exception e) {}

                if (MAKE_DATA) {
                    try {
                        Data d = listing.getDataAt(addr);
                        if (d == null || !d.isDefined())
                            listing.createData(addr, new UnsignedIntegerDataType());
                    } catch (Exception e) {}
                }
                nRegs++;
            }
        }

        println("");
        println(String.format("Done. created %d blocks, annotated %d existing blocks, "
                + "labelled %d registers, skipped %d overlapping bases.",
                nBlocks, nAnnotated, nRegs, nSkipped));
        StringBuilder ps = new StringBuilder();
        for (String k : new TreeSet<String>(groups.keySet())) {
            if (ps.length() > 0) ps.append(", ");
            ps.append(k);
        }
        println("Peripheral prefixes parsed: " + ps);
    }
}

// Companion to TiMemMapFromHeaders.java. Populates the spaces the generic script
// leaves blank, because they are not register-offset headers:
//
//   * CCFG (0x4E020000, 0x800) and FCFG (0x4E000000, 0x400) -- C struct typedefs
//     in hw_ccfg.h / hw_fcfg.h. Field layout is hard-coded below (offsets
//     cross-checked against the ROM: FCFG.criticalTrim.crc32 @0x3C ==
//     ROM CRC32(FCFG,0x3C); CCFG.debugCfg.authorization @0x7D0; pwdHash @0x7DC;
//     bootCfg.crc32 @0x0C; flashProt @0x20 -> VIMS.WEPRA/B/AUX).
//   * The ARM Cortex-M0+ core / System Control Space at 0xE00xxxxx, which the
//     generic script skips. Creates CPU_BPU, CPU_SCS (one block covering
//     NVIC/SYSTICK/SCB/DCB/SCSCS), and CPU_ROM_TABLE, and labels their
//     registers from the hw_*.h headers.
//
// Safe to run before or after TiMemMapFromHeaders.java: existing blocks are
// reused, missing ones created. One undoable transaction.
//
//@category CC23x0
//@menupath Tools.CC23x0.Populate CCFG/FCFG and core space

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
import ghidra.program.model.data.DataType;
import ghidra.program.model.data.ByteDataType;
import ghidra.program.model.data.UnsignedShortDataType;
import ghidra.program.model.data.UnsignedIntegerDataType;
import ghidra.program.model.data.ArrayDataType;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class TiConfigAndCoreMap extends GhidraScript {

    static final String HEADER_DIR = null;   // null -> prompt (for core-space headers)

    static final Pattern RE_OFF = Pattern.compile(
        "^\\s*#define\\s+(\\w+)_O_(\\w+)\\s+(0x[0-9A-Fa-f]+)U?");

    private Memory mem;
    private AddressSpace space;
    private SymbolTable symtab;
    private Listing listing;

    // ---- a config-struct field: offset, size(bytes), name, comment ----
    static class Fld {
        long off; int size; String name; String cmt;
        Fld(long o, int s, String n, String c) { off = o; size = s; name = n; cmt = c; }
    }

    private List<String> readLines(File f) throws Exception {
        List<String> out = new ArrayList<String>();
        BufferedReader r = new BufferedReader(
            new InputStreamReader(new FileInputStream(f), StandardCharsets.ISO_8859_1));
        try { String l; while ((l = r.readLine()) != null) out.add(l); }
        finally { r.close(); }
        return out;
    }

    private MemoryBlock ensureBlock(String name, long base, long size, String comment) {
        Address start = space.getAddress(base);
        MemoryBlock b = mem.getBlock(start);
        if (b != null) { println(String.format("reuse %-14s @ 0x%08X", b.getName(), base)); return b; }
        Address end = space.getAddress(base + size - 1);
        if (mem.intersects(start, end)) {
            println(String.format("skip  %-14s @ 0x%08X (partial overlap)", name, base));
            return null;
        }
        try {
            b = mem.createUninitializedBlock(name, start, size, false);
            b.setRead(true); b.setWrite(true); b.setExecute(false); b.setVolatile(true);
            if (comment != null) b.setComment(comment);
            println(String.format("block %-14s @ 0x%08X  size=0x%X", name, base, size));
            return b;
        } catch (Exception e) {
            println(String.format("ERROR block %s @ 0x%08X: %s", name, base, e));
            return null;
        }
    }

    private DataType dtFor(int size) {
        if (size == 1) return new ByteDataType();
        if (size == 2) return new UnsignedShortDataType();
        if (size == 4) return new UnsignedIntegerDataType();
        if (size <= 64) return new ArrayDataType(new ByteDataType(), size, 1);
        return null; // large region: label + comment only
    }

    private void applyFields(String prefix, long base, List<Fld> fields) {
        for (Fld f : fields) {
            Address a = space.getAddress(base + f.off);
            try { symtab.createLabel(a, prefix + "_" + f.name, SourceType.USER_DEFINED); } catch (Exception e) {}
            String cmt = String.format("%s  (+0x%X)", f.name, f.off);
            if (f.cmt != null && !f.cmt.isEmpty()) cmt += "\n" + f.cmt;
            try { listing.setComment(a, CommentType.PLATE, cmt); } catch (Exception e) {}
            DataType dt = dtFor(f.size);
            if (dt != null) {
                try {
                    Data d = listing.getDataAt(a);
                    if (d == null || !d.isDefined()) listing.createData(a, dt);
                } catch (Exception e) {}
            }
        }
    }

    private int labelCoreRegs(File dir, String file, String prefix, long base) {
        File f = new File(dir, file);
        if (!f.exists()) { println("  (missing " + file + ")"); return 0; }
        int n = 0;
        try {
            String lastCmt = null;
            for (String line : readLines(f)) {
                Matcher m = RE_OFF.matcher(line);
                if (m.find()) {
                    if (!m.group(1).equals(prefix)) { lastCmt = null; continue; }
                    long off = Long.parseLong(m.group(3).substring(2), 16);
                    Address a = space.getAddress(base + off);
                    if (mem.getBlock(a) == null) { lastCmt = null; continue; }
                    try { symtab.createLabel(a, prefix + "_" + m.group(2), SourceType.USER_DEFINED); } catch (Exception e) {}
                    String cmt = String.format("%s  (+0x%X)", m.group(2), off);
                    if (lastCmt != null) cmt += "\n" + lastCmt;
                    try { listing.setComment(a, CommentType.PLATE, cmt); } catch (Exception e) {}
                    try {
                        Data d = listing.getDataAt(a);
                        if (d == null || !d.isDefined()) listing.createData(a, new UnsignedIntegerDataType());
                    } catch (Exception e) {}
                    n++;
                    lastCmt = null;
                } else {
                    String t = line.trim();
                    if (t.startsWith("//") && !t.matches("^//[\\*\\s]*$")) {
                        String c = t.substring(2).trim();
                        if (!c.isEmpty() && !c.startsWith("Register:") && !c.startsWith("Field:")) lastCmt = c;
                    } else if (!t.isEmpty()) lastCmt = null;
                }
            }
        } catch (Exception e) { println("  warn: " + file + ": " + e); }
        return n;
    }

    private List<Fld> ccfgFields() {
        List<Fld> L = new ArrayList<Fld>();
        L.add(new Fld(0x000, 4, "bootCfg_pBldrVtor", "Bootloader VTOR ptr (0xFFFFFFF0=use FCFG, 0xFFFFFFFC=forbid, 0xFFFFFFFF=undef)"));
        L.add(new Fld(0x004, 4, "bootCfg_bldrParam", "Bootloader parameter (serialRomBldrParam): [0]bldrEn [1]pinTrigEn [2]pinTrigLevel ..."));
        L.add(new Fld(0x008, 4, "bootCfg_pAppVtor", "Application VTOR ptr (0xFFFFFFFF=none)"));
        L.add(new Fld(0x00C, 4, "bootCfg_crc32", "CRC32 of bootCfg. ROM validates this; mismatch => CCFG invalid => device falls to SACI"));
        L.add(new Fld(0x010, 8, "res0", "reserved"));
        L.add(new Fld(0x018, 4, "permissions", "0xA=ALLOW else FORBID, AND-ed with FCFG. [3:0]allowReturnToFactory [7:4]allowFakeStby [11:8]allowToolsClientMode [15:12]allowChipErase [19:16]allowFlashProgram [23:20]allowFlashVerify [27:24]allowEnergyTrace [31:28]allowDebugPort"));
        L.add(new Fld(0x01C, 4, "misc", "[2:0]saciTimeoutExp (0=inf, else (2^e)*64ms)  [3]saciTimeoutOverride"));
        L.add(new Fld(0x020, 4, "flashProt_writeEraseProt_mainSectors0_31", "Sticky-0 -> VIMS.WEPRA (sectors 0-31, 1 bit/sector, 0=protected)"));
        L.add(new Fld(0x024, 4, "flashProt_writeEraseProt_mainSectors32_255", "Sticky-0 -> VIMS.WEPRB (sectors 32-255, 1 bit/8 sectors)"));
        L.add(new Fld(0x028, 4, "flashProt_writeEraseProt_auxSectors", "Sticky-0 -> VIMS.WEPRAUX. [0]ccfgSector [1]fcfgSector [2]engrSector"));
        L.add(new Fld(0x02C, 4, "flashProt_res", "reserved"));
        L.add(new Fld(0x030, 4, "flashProt_chipEraseRetain_mainSectors0_31", "Chip-erase optional-retain mask, sectors 0-31"));
        L.add(new Fld(0x034, 4, "flashProt_chipEraseRetain_mainSectors32_255", "Chip-erase optional-retain mask, sectors 32-255"));
        L.add(new Fld(0x038, 8, "flashProt_res0", "reserved"));
        L.add(new Fld(0x040, 0, "hwInitCopyList", "HW init copy-list (451 words) applied before app entry; also pads CCFG to 0x800"));
        L.add(new Fld(0x74C, 4, "crc32", "CRC32 over bootCfg..hwInitCopyList"));
        L.add(new Fld(0x750, 0, "userRecord", "User record, 128B. Last word = CRC over first 124B (SACI GET_CCFG_USER_REC / verifyCcfg)"));
        L.add(new Fld(0x7CC, 4, "userRecord_crc32", "CRC32 over first 124B of userRecord"));
        L.add(new Fld(0x7D0, 1, "debugCfg_authorization", "0xA5=password required, 0x5A=open, 0x00/other=FORBID. ROM REQ_PWD_ID/SUBMIT_AUTH gate"));
        L.add(new Fld(0x7D1, 1, "debugCfg_allowBldr", "0xA5=allow bootloader debug, 0x00/other=forbid"));
        L.add(new Fld(0x7D2, 2, "debugCfg_res0", "reserved"));
        L.add(new Fld(0x7D4, 8, "debugCfg_pwdId", "64b password ID (public lookup label, not secret)"));
        L.add(new Fld(0x7DC, 32, "debugCfg_pwdHash", "SHA-256 hash of debug password (checked by SUBMIT_AUTH)"));
        L.add(new Fld(0x7FC, 4, "debugCfg_crc32", "CRC32 of debugCfg fields (separate from bootCfg.crc32)"));
        return L;
    }

    private List<Fld> fcfgFields() {
        List<Fld> L = new ArrayList<Fld>();
        L.add(new Fld(0x000, 4, "criticalTrim_sramRepair_magicWord", "SRAMREP_MAGICWORD => criticalTrim valid (offset 0, hardcoded in ASM)"));
        L.add(new Fld(0x004, 1, "criticalTrim_sramRepair_numBits", "bits to shift through SRAM repair chain"));
        L.add(new Fld(0x005, 23, "criticalTrim_sramRepair_data", "SRAM repair chain data (MSB first, max 184b)"));
        L.add(new Fld(0x01C, 2, "criticalTrim_hfoscTrim_initial", "HFOSC trim initial -> CKMD.TRIM0"));
        L.add(new Fld(0x01E, 2, "criticalTrim_hfoscTrim_final", "HFOSC trim final"));
        L.add(new Fld(0x020, 2, "criticalTrim_flashTrim_flws1t", "Flash 1T waitstates initial/final"));
        L.add(new Fld(0x022, 2, "criticalTrim_flashTrim_flws2t", "Flash 2T waitstates initial/final"));
        L.add(new Fld(0x024, 4, "criticalTrim_flashTrim_ptrmc0", "Flash trim PTRMC0"));
        L.add(new Fld(0x028, 4, "criticalTrim_flashTrim_b0trmc1", "Flash trim B0TRMC1"));
        L.add(new Fld(0x02C, 4, "criticalTrim_flashTrim_b0trmc0", "Flash trim B0TRMC0"));
        L.add(new Fld(0x030, 4, "criticalTrim_pmuTrim_timmute0", "PMU trim: GLDO/BIAS/BGAP/DigLDO (vref/vbg/vddsbod/iref...)"));
        L.add(new Fld(0x034, 4, "criticalTrim_pmuTrim_timmute1", "PMU trim: VDDR/VDDRSL/BOD..."));
        L.add(new Fld(0x038, 1, "criticalTrim_sysTickRvrTrimStep", "SysTick reload = min time per trim step (cycles)"));
        L.add(new Fld(0x039, 1, "criticalTrim_trimFlags", "[0]disableBodDuringTrim  [5:1]enableBodDelaySteps"));
        L.add(new Fld(0x03A, 1, "criticalTrim_flashVerifyWaitStates", "[3:0]flashVerifyWaitStates"));
        L.add(new Fld(0x03B, 1, "criticalTrim_res1", "padding"));
        L.add(new Fld(0x03C, 4, "criticalTrim_crc32", "CRC32 of criticalTrim. ROM: CRC32(FCFG,0x3C) == *(FCFG+0x3C)"));
        L.add(new Fld(0x040, 8, "res0", "reserved"));
        L.add(new Fld(0x048, 4, "permissions", "0xA=ALLOW else FORBID, AND-ed with CCFG. nibbles as in CCFG.permissions"));
        L.add(new Fld(0x04C, 4, "misc", "[2:0]saciTimeoutExp"));
        L.add(new Fld(0x050, 8, "deviceInfo_uuid", "64b device-unique UUID"));
        L.add(new Fld(0x058, 6, "deviceInfo_bleAddr", "48b BLE address"));
        L.add(new Fld(0x05E, 2, "deviceInfo_res0", "padding"));
        L.add(new Fld(0x060, 8, "deviceInfo_macAddr", "64b IEEE MAC address"));
        L.add(new Fld(0x068, 16, "deviceInfo_dieId", "128b die identifier (lot/wafer/X/Y/date). SACI GET_DIE_ID source"));
        L.add(new Fld(0x078, 4, "deviceInfo_res1", "reserved"));
        L.add(new Fld(0x07C, 4, "deviceInfo_partId", "[15:0]part [23:16]variant [27:24]minorRev [30:28]majorRev [31]partIdValid"));
        L.add(new Fld(0x080, 4, "flashProt_writeEraseProt_mainSectors0_31", "Sticky-0 -> VIMS.WEPRA"));
        L.add(new Fld(0x084, 4, "flashProt_writeEraseProt_mainSectors32_255", "Sticky-0 -> VIMS.WEPRB"));
        L.add(new Fld(0x088, 4, "flashProt_writeEraseProt_auxSectors", "Sticky-0 -> VIMS.WEPRAUX. [0]ccfg [1]fcfg [2]engr"));
        L.add(new Fld(0x08C, 4, "flashProt_res", "reserved"));
        L.add(new Fld(0x090, 0, "generalTrims", "General trims (copy-list format) to end of FCFG (0x400)"));
        return L;
    }

    public void run() throws Exception {
        mem = currentProgram.getMemory();
        space = currentProgram.getAddressFactory().getDefaultAddressSpace();
        symtab = currentProgram.getSymbolTable();
        listing = currentProgram.getListing();

        // ---- 1) CCFG / FCFG config structs ----
        if (ensureBlock("CCFG", 0x4E020000L, 0x800, "CCFG  Customer Configuration  base=0x4E020000") != null)
            applyFields("CCFG", 0x4E020000L, ccfgFields());
        if (ensureBlock("FCFG", 0x4E000000L, 0x400, "FCFG  Factory Configuration  base=0x4E000000") != null)
            applyFields("FCFG", 0x4E000000L, fcfgFields());

        // ---- 2) ARM Cortex-M0+ core / System Control Space ----
        File dir = (HEADER_DIR != null) ? new File(HEADER_DIR)
                 : askDirectory("Select directory with hw_*.h (for core registers)", "Choose");

        ensureBlock("CPU_BPU", 0xE0002000L, 0x1000, "Breakpoint Unit");
        ensureBlock("CPU_SCS", 0xE000E000L, 0x1000, "System Control Space (NVIC/SysTick/SCB/DCB/SCSCS)");
        ensureBlock("CPU_ROM_TABLE", 0xE00FF000L, 0x1000, "CPU ROM Table");

        int n = 0;
        n += labelCoreRegs(dir, "hw_bpu.h",     "BPU",     0xE0002000L);
        n += labelCoreRegs(dir, "hw_nvic.h",    "NVIC",    0xE000E000L);
        n += labelCoreRegs(dir, "hw_systick.h", "SYSTICK", 0xE000E010L);
        n += labelCoreRegs(dir, "hw_scb.h",     "SCB",     0xE000ED00L);
        n += labelCoreRegs(dir, "hw_dcb.h",     "DCB",     0xE000ED30L);
        n += labelCoreRegs(dir, "hw_scscs.h",   "SCSCS",   0xE000EFC0L);

        println("");
        println("Done. CCFG/FCFG fields labelled; core-space registers labelled: " + n);
    }
}

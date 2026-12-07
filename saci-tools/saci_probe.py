#!/usr/bin/env python3
# SACI permission probes for the attached CC2340.
#
# Probes:
#   1  NOP sanity
#   2  GET_DIE_ID
#   3  REQ_PWD_ID            (reads CCFG authorization byte)
#   4  GET_CCFG_USER_REC
#   5  VERIFY_MAIN           blank-check on sector 0
#   5b verify_all_flash_blank blank-map of all 256 main sectors
#   6  keyed PROG_MAIN       no-op 0xFF write on picked sectors
#   7  TOOLS_CLIENT          exits SACI into TOOLS tier (must run LAST)
#
# Probes 1..5b are read-only. Probes 6 and 7 touch state:
#   Probe 6 runs the flash FSM program cycle. Payload is all-1s, which cannot
#     change NOR cell state, but the FSM still runs and ECC behaviour on
#     all-FF payloads has not been verified. Use --no-prog to skip entirely,
#     or --prog-blank-only to only hit blank sectors.
#   Probe 7 promotes tier to TOOLS; harmless (clears at POR) but any further
#     flash-touching SACI command after it hangs the mailbox.
#
# Based on the same raw-CoreSight pattern as saci_flash.py: arm via
# SEC_AP.RSTCTL=0x5C, then drive SEC-AP mailbox regs 0..3 directly.

import sys, time, struct, argparse, pylink

ap = argparse.ArgumentParser(description="Non-destructive SACI permission probes.")
g = ap.add_mutually_exclusive_group()
g.add_argument("--no-prog", action="store_true",
               help="Skip Probe 6 entirely (no PROG_MAIN FSM cycle anywhere). "
                    "Use this on irreplaceable parts with live firmware.")
g.add_argument("--prog-blank-only", action="store_true",
               help="In Probe 6, only target sectors Probe 5b classified as BLANK. "
                    "No PROG_MAIN cycle will touch a non-blank (firmware) sector. "
                    "If no blank sector exists, Probe 6 is skipped (no 0x7F000 fallback).")
args = ap.parse_args()

DP_ABORT, DP_CTRLSTAT, DP_SELECT = 0, 1, 2
SEC_RST = 0x02000010
SEC_MB  = 0x02000000
TXD, TXCTL, RXD, RXCTL = 0, 1, 2, 3

RESULTS = {
    0x00: "SUCCESS",
    0x80: "INVALID_CMD_ID",
    0x81: "INVALID_ADDRESS",
    0x82: "INVALID_SIZE",
    0x83: "INVALID_KEY",
    0x84: "FLASH_FSM",
    0x85: "PARAM_BUF_OVFL",
    0x86: "NOT_ALLOWED",
    0x87: "CRC32_MISMATCH",
    0x88: "INVALID_PWD",
    0x89: "BLANK_CHECK (not blank)",
    0xFF: "CMD_FAILED",
}
def rc(code):
    return RESULTS.get(code, f"UNKNOWN(0x{code:02X})")

jl = pylink.JLink()
jl.open()
jl.set_tif(pylink.enums.JLinkInterfaces.SWD)
jl.set_speed(4000)

def dpup():
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT, 0x1E, ap=False)
    jl.coresight_write(DP_CTRLSTAT, 0x50000000, ap=False)
    for _ in range(200):
        if (jl.coresight_read(DP_CTRLSTAT, ap=False) & 0xA0000000) == 0xA0000000:
            break

def apw(r, v): jl.coresight_write(r, v, ap=True)
def apr(r):    return jl.coresight_read(r, ap=True)
def sel(s):    jl.coresight_write(DP_SELECT, s, ap=False)

def arm():
    """Reset-into-SACI via SEC_AP.RSTCTL, then switch to mailbox bank, drain RXD."""
    dpup()
    sel(SEC_RST)
    try:
        apw(2, 0x5C)
    except Exception:
        pass
    time.sleep(0.05)
    dpup()
    sel(SEC_MB)
    for _ in range(16):
        if apr(RXCTL) & 1:
            apr(RXD)
        else:
            break

def send(word, first):
    for _ in range(20000):
        if not (apr(TXCTL) & 1):
            break
    apw(TXCTL, 0x02 if first else 0x00)
    apw(TXD, word)

def recv_word(budget=400000):
    for _ in range(budget):
        if apr(RXCTL) & 1:
            break
    return apr(RXD)

def recv_word_with_timeout(budget=200000, tag=""):
    """Returns word, or None if we spun past the budget. Prints a short
    diagnostic so we can see WHERE in the probe sequence a hang occurs."""
    import time
    t0 = time.time()
    got = False
    for i in range(budget):
        if apr(RXCTL) & 1:
            got = True
            break
    dt = time.time() - t0
    if not got:
        # one final sample of registers to show chip state
        rxctl = apr(RXCTL); txctl = apr(TXCTL)
        print(f"    [recv_word timeout {tag}: {dt:.1f}s, RXCTL=0x{rxctl:08X} TXCTL=0x{txctl:08X}]", flush=True)
        return None
    return apr(RXD)

def cmd(first_word, params=()):
    """Send command, return response header + any trailing data words."""
    send(first_word, True)
    for p in params:
        send(p, False)
    for _ in range(20000):
        if not (apr(TXCTL) & 1):
            break
    hdr = recv_word()
    rcmd  = hdr & 0xFF
    rseq  = (hdr >> 8)  & 0xFF
    result = (hdr >> 16) & 0xFF
    rwc   = (hdr >> 24) & 0xFF
    data = []
    # response wc=0 can still mean "1 header word only". Only drain if wc>0.
    for _ in range(rwc):
        data.append(recv_word())
    return rcmd, rseq, result, rwc, data

def hexdump(bs):
    lines = []
    for i in range(0, len(bs), 16):
        chunk = bs[i:i+16]
        hx = " ".join(f"{b:02X}" for b in chunk)
        ascii_ = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"    {i:04X}  {hx:<48s}  {ascii_}")
    return "\n".join(lines)

def section(title):
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)

# -----------------------------------------------------------------------------

arm()

section("Probe 1  —  NOP (0x01) sanity")
_, _, result, wc, data = cmd(0x00010001)
print(f"  result=0x{result:02X} {rc(result)}   (expect SUCCESS if mailbox is armed)")

section("Probe 2  —  GET_DIE_ID (0x03)")
_, _, result, wc, data = cmd(0x00010003)
print(f"  result=0x{result:02X} {rc(result)}   rwc={wc}")
if result == 0x00 and len(data) >= 4:
    die = b"".join(struct.pack("<I", w) for w in data[:4])
    print("  dieId (16 bytes):")
    print(hexdump(die))
    print(f"  compare against bench FCFG @0x068:")
    print(f"     bench: 40006482 00000000 624C5A00 C20E80D0  (little-endian words)")
    print(f"     this:  {data[0]:08X} {data[1]:08X} {data[2]:08X} {data[3]:08X}")

section("Probe 3  —  REQ_PWD_ID (0x05)  [reads CCFG+0x7D0 authorization]")
#
# Per ROM case 0x05 handler table:
#   CCFG invalid → 0x86 rwc=0
#   CCFG valid + auth == 0xA5 (PASSWORD) → 0x00 rwc=2 (+ pwdId words)
#   CCFG valid + auth == 0x5A (OPEN)     → 0x00 rwc=0
#   CCFG valid + auth == anything else   → 0x86 rwc=0 (FORBID)
# So rwc distinguishes PASSWORD vs OPEN inside the SUCCESS branch.
_, _, result, wc, data = cmd(0x00010005)
print(f"  result=0x{result:02X} {rc(result)}   rwc={wc}")
if result == 0x00 and wc == 2:
    print("  authorization == 0xA5 (PASSWORD mode)")
    pw = struct.pack("<II", data[0], data[1])
    print("  pwdId (8 bytes):  " + " ".join(f"{b:02X}" for b in pw))
elif result == 0x00 and wc == 0:
    print("  authorization == 0x5A (OPEN)")
    print("  → CCFG policy-authorizes debug. If AHB is still closed, the lock")
    print("    must be at the other gate (allowDebugPort → CCFG DBGDIS).")
elif result == 0x86:
    print("  authorization is NOT 0xA5 AND NOT 0x5A → FORBID (likely 0x00).")
    print("  Debug is policy-forbidden; no SACI auth can retroactively open it.")

section("Probe 4  —  GET_CCFG_USER_REC (0x04)  [128 bytes of CCFG+0x770]")
_, _, result, wc, data = cmd(0x00010004)
print(f"  result=0x{result:02X} {rc(result)}   rwc={wc}")
if result == 0x00 and wc > 0:
    rec = b"".join(struct.pack("<I", w) for w in data[:wc])
    print(f"  userRecord ({len(rec)} bytes):")
    print(hexdump(rec))
elif result == 0x86:
    print("  CCFG CRC is NOT valid on this part. That is interesting on its own —")
    print("  on a stock part the CCFG CRC should pass. Investigate.")

# --- VERIFY_MAIN helpers ---------------------------------------------------
#
# Header byte layout at mailbox offset +0x18:
#   byte 0 (bits  7:0 ) = cmdId
#   byte 1 (bits 15:8 ) = seq
#   byte 2 (bits 23:16) = wc low
#   byte 3 (bits 31:24) = wc high
# (so to put 0x8000 into wc, you OR 0x80000000 into the word, not 0x80010000.)
#
# Blank-check mode is bit15 of the wc ushort = bit31 of the header word.

def verify_blank_sector(addr):
    """VERIFY_MAIN(addr, 0x800, 0) with blank-check flag. Returns status code."""
    # header = cmd=0x10 | seq=0x01<<8 | wc=0x8000<<16  = 0x80000110
    _, _, r, _, _ = cmd(0x80000110, params=(addr, 0x00000800, 0x00000000))
    return r

def verify_blank_crc_sector(addr, crc32):
    """VERIFY_MAIN(addr, 0x800, crc32) non-blank mode. Returns status code."""
    # header = cmd=0x10 | seq=0x01<<8 | wc=0 — plain CRC32 compare
    _, _, r, _, _ = cmd(0x00000110, params=(addr, 0x00000800, crc32 & 0xFFFFFFFF))
    return r

# --- PROG_MAIN keyed probe -------------------------------------------------
#
# SACI PROG_* commands (0x0C, 0x0D, 0x0E, 0x0F) pass word 1 of the request
# into Flash_ProgramRegion @ 0f001e94 as its first argument. That function
# compares it against DAT_0f00225c = 0xB7E3A08F. Word 1 is NOT padding — it
# is the flash key. A WRONG key triggers a destructive side effect in
# Flash_ProgramRegion's unwind path that full-wipes the chip. A CORRECT key
# lets the operation proceed through Flash_IsSectorWritable() and from there
# cleanly returns one of 0x00/0x84/0x86.
#
# With the correct key and an all-0xFF payload we have a truly safe probe:
#   * NOR flash cells can never change state when you write 1s onto them;
#     programming 0xFF over anything produces no bit transitions.
#   * Flash_IsSectorWritable gates the call on BootState[9]==ALLOW *and* the
#     sector's WEPRA bit. If either fails the handler returns 0x86 BEFORE
#     ever reaching Flash_ProgramRegion -- no FSM activity at all.
#   * If both gates pass, the FSM runs the program cycle, cells don't change,
#     controller returns 0x00 or 0x84 depending on its verify behaviour.
#
# Result interpretation:
#   0x00  = ALLOW + this sector WEPRA-writable. Program cycle "succeeded".
#   0x84  = ALLOW + WEPRA-writable but FSM refused the no-op cycle. Still a
#           positive signal that the global allowFlashProgram gate is open.
#   0x86  = gate FAILED. Either allowFlashProgram=FORBID (global) or this
#           sector is WEPRA-protected. Not distinguishable from one sector,
#           but across diverse sectors a uniform 0x86 strongly implies global.
#   0x83  = INVALID_KEY. Shouldn't happen — we send the right key — would
#           indicate the key constant moved between ROM versions.

FLASH_KEY = 0xB7E3A08F

def probe_prog_main_keyed(addr):
    """One-flash-word 0xFF no-op write with correct key. Returns status code
    or None on timeout. Prints progress so we can see WHERE a stall occurs."""
    hdr = 0x0010010E
    params = (FLASH_KEY, addr, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
    print(f"    sending PROG_MAIN @0x{addr:05X} (wc=16, key=0x{FLASH_KEY:08X})...", flush=True)
    send(hdr, True)
    for p in params:
        send(p, False)
    # drain TX
    for _ in range(20000):
        if not (apr(TXCTL) & 1): break
    hdr_resp = recv_word_with_timeout(tag=f"hdr@0x{addr:05X}")
    if hdr_resp is None:
        return None
    result = (hdr_resp >> 16) & 0xFF
    rwc    = (hdr_resp >> 24) & 0xFF
    for _ in range(rwc):
        _ = recv_word_with_timeout(tag=f"data@0x{addr:05X}")
    return result

# ---------------------------------------------------------------------------

section("Probe 5  —  VERIFY_MAIN blank-check on sector 0 (0x10 w/ bit15)")
result = verify_blank_sector(0x00000000)
print(f"  sector 0x00000  result=0x{result:02X} {rc(result)}")
flash_verify_allowed = None  # will be set based on result
if result == 0x86:
    print("  -> allowFlashVerify is FORBID.")
    flash_verify_allowed = False
elif result == 0x89:
    print("  -> allowFlashVerify is ALLOW. Sector 0 is NOT blank (expected: firmware).")
    print("     We now have a CRC32 oracle for every sector — known-plaintext sector matching unlocked.")
    flash_verify_allowed = True
elif result == 0x00:
    print("  -> allowFlashVerify is ALLOW. Sector 0 is blank (surprising; investigate).")
    flash_verify_allowed = True
elif result == 0x82:
    print("  -> INVALID_SIZE; adjust len (possibly must be a multiple of 0x800 strictly).")
elif result == 0x81:
    print("  -> INVALID_ADDRESS; adjust addr.")

section("Probe 5b  —  verify_all_flash_blank: blank-map all 256 main sectors")
#
# Sweeps every 2 KB sector in [0, 0x80000). Reports each as:
#   BLANK      (0x00  success — entire sector reads as 0xFF)
#   NOT_BLANK  (0x89  — at least one bit is cleared somewhere in the sector)
#   DENIED     (0x86  — allowFlashVerify closed OR per-sector denial)
#   ERR        (anything else)
#
# At the end, prints a run-length summary and the list of blank sectors.
blank_sectors = []
nonblank_sectors = []
denied_sectors = []
error_sectors = []
if flash_verify_allowed is False:
    print("  SKIPPED — Probe 5 showed allowFlashVerify = FORBID. Sweep would be all 0x86.")
else:
    print("  sweeping 256 sectors (one dot per 16 sectors)...")
    for i in range(256):
        a = i * 0x800
        r = verify_blank_sector(a)
        if r == 0x00:
            blank_sectors.append(a)
        elif r == 0x89:
            nonblank_sectors.append(a)
        elif r == 0x86:
            denied_sectors.append(a)
        else:
            error_sectors.append((a, r))
        if (i + 1) % 16 == 0:
            sys.stdout.write(".")
            sys.stdout.flush()
    print()
    print(f"  blank   : {len(blank_sectors):3d} sectors")
    print(f"  !blank  : {len(nonblank_sectors):3d} sectors")
    print(f"  denied  : {len(denied_sectors):3d} sectors")
    print(f"  errors  : {len(error_sectors):3d} sectors")
    if blank_sectors:
        # print blank sectors as hex-range run-lengths
        runs = []
        start = prev = blank_sectors[0]
        for a in blank_sectors[1:]:
            if a == prev + 0x800:
                prev = a
            else:
                runs.append((start, prev))
                start = prev = a
        runs.append((start, prev))
        print("  blank run(s):")
        for s, e in runs:
            n = (e - s) // 0x800 + 1
            print(f"     0x{s:05X} .. 0x{e+0x7FF:05X}   ({n} sectors, {n*2} KB)")
    if nonblank_sectors:
        # show the firmware range at a glance
        print(f"  !blank range: 0x{nonblank_sectors[0]:05X} .. 0x{nonblank_sectors[-1]+0x7FF:05X}")
    if error_sectors:
        for a, r in error_sectors[:8]:
            print(f"     ERR 0x{a:05X}: {rc(r)}")
        if len(error_sectors) > 8:
            print(f"     ... +{len(error_sectors)-8} more")

section("Probe 6  —  keyed PROG_MAIN (0xFF no-op write) for allowFlashProgram")
#
# Pre-flight safety audit (read the top of the script before touching this):
#   1. The FLASH_KEY constant below MUST be 0xB7E3A08F. A wrong value here
#      triggers the Flash_ProgramRegion destructive-unwind path and wipes
#      the entire chip. Do not change it.
#   2. Target picks are diverse (first blank, last blank, non-blank). We
#      do not probe every sector — the signal is in the across-sector
#      agreement, not in the count.
#   3. Payload is 0xFFFFFFFF ×4 (= one flash word of all-1s). NOR cells
#      cannot change state when written with 1s; this is a true no-op
#      regardless of the sector's pre-state.
#
# Safety modes (CLI):
#   --no-prog          : skip this probe entirely. Use on live firmware you
#                        cannot risk losing.
#   --prog-blank-only  : only target BLANK sectors. The FSM program cycle
#                        still runs, but it never touches a sector that
#                        holds firmware. If no blank sector exists, skip.
#
# If any of these invariants change, STOP. Re-read Flash_ProgramRegion
# (0f001e94) and the handler for cmd 0x0E before running against an
# irreplaceable part.

assert FLASH_KEY == 0xB7E3A08F, "FLASH_KEY must be 0xB7E3A08F — do not probe otherwise"

prog_main_allowed = None
results = []

if args.no_prog:
    print("  SKIPPED — --no-prog set. No PROG_MAIN cycle issued.")
else:
    probe_targets = []
    if blank_sectors:
        probe_targets.append(("first blank", blank_sectors[0]))
        if len(blank_sectors) > 1:
            probe_targets.append(("last blank", blank_sectors[-1]))
    if not args.prog_blank_only:
        if nonblank_sectors:
            probe_targets.append(("last non-blank", nonblank_sectors[-1]))
        if not probe_targets:
            probe_targets.append(("0x7F000 fallback", 0x7F000))
    else:
        if not probe_targets:
            print("  SKIPPED — --prog-blank-only set and no blank sectors found.")
            print("  No fallback target (0x7F000 might hold firmware). Nothing to probe.")

    for label, a in probe_targets:
        r = probe_prog_main_keyed(a)
        results.append((label, a, r))
        if r is None:
            print(f"  {label:<18s} @ 0x{a:05X}  *** TIMEOUT — no response from chip ***")
            print("     stopping probe 6; later targets would almost certainly do the same.")
            break
        print(f"  {label:<18s} @ 0x{a:05X}  result=0x{r:02X} {rc(r)}")

codes = [r for _, _, r in results if r is not None]
if not results:
    # --no-prog, or --prog-blank-only with no blanks. Nothing to interpret.
    prog_main_allowed = None
elif any(r is None for _, _, r in results):
    prog_main_allowed = None
    print()
    print("  ** PROG_MAIN hangs ** — the chip accepts the command but never sends a response.")
    print("  Possible reasons: dispatcher's response-ready signal depends on a BootState bit")
    print("  that's not set in this flow, or Flash_ProgramRegion wedges in Flash_WaitFsmDone.")
    print("  We can't conclude anything about allowFlashProgram from a non-response.")
elif any(r in (0x00, 0x84) for r in codes):
    prog_main_allowed = True
    print()
    print("  ** allowFlashProgram is ALLOW ** (at least one probe passed the gate)")
elif all(r == 0x86 for r in codes):
    prog_main_allowed = False
    print()
    print("  All diverse sectors returned NOT_ALLOWED — allowFlashProgram is")
    print("  almost certainly FORBID (global gate). Multi-sector agreement rules")
    print("  out 'every sector happens to be WEPRA-protected.'")
elif any(r == 0x83 for r in codes):
    print()
    print("  *** 0x83 INVALID_KEY observed ***")
    print("  This should NEVER happen — probe aborted before destructive effect.")
    print("  Check if DAT_0f00225c constant has moved in this ROM revision.")
    prog_main_allowed = None
else:
    print()
    print("  Ambiguous mix — review the per-sector table above.")

# --- PROBE 7 IS LAST because it leaves the chip in TOOLS tier ----------------
# TOOLS_CLIENT promotes tier=0x10 and sets BootState[0x14]=0x55. In TOOLS tier
# the dispatcher sandboxes flash operations — PROG_MAIN / VERIFY_MAIN requests
# don't return a clean error, they just hang the mailbox. So any probe that
# needs a flash-touching command MUST run before this one. If you add new
# flash-touching probes, put them above TOOLS_CLIENT, not below.

section("Probe 7  —  TOOLS_CLIENT (0x17)  [probes allowToolsClientMode]")
_, _, result, wc, data = cmd(0x00010017)
tools_client_allowed = None
print(f"  result=0x{result:02X} {rc(result)}   rwc={wc}")
if result == 0x00:
    tools_client_allowed = True
    print("  -> allowToolsClientMode is ALLOW. ** BIG DEAL **")
    print("     Tier is now TOOLS (0x10), BootState[0x14]=0x55.")
    print("     Site 2 AHB enable is reachable on the next boot path without any glitch.")
elif result == 0x86:
    tools_client_allowed = False
    print("  -> allowToolsClientMode is FORBID.")

section("Exit SACI (cmd 0x07)")
if tools_client_allowed:
    print("  SKIPPED — Probe 7 succeeded, SACI has already exited and the chip is now")
    print("  halted in Boot_Main's post-Site-2 WFI loop with AHB-AP ENABLED. Cmd 0x07")
    print("  would just hang the mailbox. Attach your debugger instead; no reset needed.")
else:
    _, _, result, wc, data = cmd(0x00010007)
    print(f"  result=0x{result:02X} {rc(result)}")

jl.close()
print()
print("[*] Probe pass complete.")
print(f"[*] allowFlashVerify     = {flash_verify_allowed}")
print(f"[*] allowFlashProgram    = {prog_main_allowed}")
print(f"[*] allowToolsClientMode = {tools_client_allowed}")

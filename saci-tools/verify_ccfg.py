#!/usr/bin/env python3
# CCFG sector verifier via SACI_CMD_FLASH_VERIFY_CCFG_SECTOR (cmd 0x11).
#
# The chip-side oracle is an AGGREGATE AND of four part CRCs (bootCfg,
# central, userRec, debugCfg). It returns one bit: SUCCESS iff ALL four
# expected CRCs match the stored data's CRCs. That means:
#   * We CAN confirm a full-CCFG hypothesis in one query.
#   * We CANNOT recover one unknown part while others are also unknown.
#     Brute-forcing one CRC alone produces only MISMATCH responses.
#
# What this script does:
#   --selftest   : verify our offline CRC32 impl matches the chip by using
#                  the userRecord part — we KNOW the stored userRec CRC
#                  because GET_CCFG_USER_REC returns it (last 4 bytes of
#                  the 128B record).
#   --test FILE  : treat FILE as a 2048-byte candidate CCFG sector,
#                  compute all 4 part CRCs offline, send them, report
#                  SUCCESS or MISMATCH.
#   --known-urec : pass user-record CRC we already read from GET_CCFG_USER_REC
#                  (default: 0x15D70E0C). The script can use this as the
#                  userRec expected CRC regardless of what's in the test file,
#                  so you can test candidates that don't include the real
#                  user record.
#
# Based on the raw-CoreSight pattern from saci_probe.py.

import sys, time, struct, argparse, binascii, pylink

DP_ABORT, DP_CTRLSTAT, DP_SELECT = 0, 1, 2
SEC_RST = 0x02000010
SEC_MB  = 0x02000000
TXD, TXCTL, RXD, RXCTL = 0, 1, 2, 3

# CCFG part offsets per TRM §9.2 Table 9-2.
CCFG_SIZE          = 0x800
BOOTCFG_DATA_OFS   = 0x000
BOOTCFG_DATA_LEN   = 0x00C          # 12 bytes
BOOTCFG_CRC_OFS    = 0x00C
CENTRAL_DATA_OFS   = 0x010
CENTRAL_DATA_LEN   = 0x74C - 0x010  # 1852 bytes
CENTRAL_CRC_OFS    = 0x74C
USERREC_DATA_OFS   = 0x750
USERREC_DATA_LEN   = 0x7CC - 0x750  # 124 bytes
USERREC_CRC_OFS    = 0x7CC
DEBUGCFG_DATA_OFS  = 0x7D0
DEBUGCFG_DATA_LEN  = 0x7FC - 0x7D0  # 44 bytes
DEBUGCFG_CRC_OFS   = 0x7FC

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
    0x89: "BLANK_CHECK",
    0xFF: "CMD_FAILED",
}
def rc(code):
    return RESULTS.get(code, f"UNKNOWN(0x{code:02X})")

# ---- Offline CRC32 helpers --------------------------------------------------
#
# TRM §9.2 p.473: poly=0x04C11DB7, init=0xFFFFFFFF, no reflection/final-XOR
# specified in prose. Standard IEEE 802.3 CRC-32 (what zlib.crc32 computes) has
# reflected input/output and final-XOR 0xFFFFFFFF. We implement both and use
# --selftest to pick the right variant.

def crc32_zlib(data: bytes) -> int:
    """Standard IEEE 802.3 CRC-32 (reflected, final XOR 0xFFFFFFFF)."""
    return binascii.crc32(data) & 0xFFFFFFFF

def crc32_plain(data: bytes) -> int:
    """Non-reflected MSB-first CRC-32 with poly 0x04C11DB7, init 0xFFFFFFFF,
    no final XOR. (What a hardware CRC accelerator without bit-reversal gives.)"""
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= (b << 24)
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (crc & 0x80000000) else ((crc << 1) & 0xFFFFFFFF)
    return crc

# ---- SACI transport (same pattern as saci_probe.py) -------------------------

def setup_jlink():
    jl = pylink.JLink()
    jl.open()
    jl.set_tif(pylink.enums.JLinkInterfaces.SWD)
    jl.set_speed(4000)
    return jl

def dpup(jl):
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT, 0x1E, ap=False)
    jl.coresight_write(DP_CTRLSTAT, 0x50000000, ap=False)
    for _ in range(200):
        if (jl.coresight_read(DP_CTRLSTAT, ap=False) & 0xA0000000) == 0xA0000000:
            break

def arm(jl):
    dpup(jl)
    jl.coresight_write(DP_SELECT, SEC_RST, ap=False)
    try:
        jl.coresight_write(2, 0x5C, ap=True)
    except Exception:
        pass
    time.sleep(0.05)
    dpup(jl)
    jl.coresight_write(DP_SELECT, SEC_MB, ap=False)
    for _ in range(16):
        if jl.coresight_read(RXCTL, ap=True) & 1:
            jl.coresight_read(RXD, ap=True)
        else:
            break

def send(jl, word, first):
    for _ in range(20000):
        if not (jl.coresight_read(TXCTL, ap=True) & 1):
            break
    jl.coresight_write(TXCTL, 0x02 if first else 0x00, ap=True)
    jl.coresight_write(TXD, word, ap=True)

def recv_word(jl, budget=400000):
    for _ in range(budget):
        if jl.coresight_read(RXCTL, ap=True) & 1:
            break
    return jl.coresight_read(RXD, ap=True)

def cmd(jl, first_word, params=()):
    send(jl, first_word, True)
    for p in params:
        send(jl, p, False)
    for _ in range(20000):
        if not (jl.coresight_read(TXCTL, ap=True) & 1):
            break
    hdr = recv_word(jl)
    result = (hdr >> 16) & 0xFF
    rwc    = (hdr >> 24) & 0xFF
    data = [recv_word(jl) for _ in range(rwc)]
    return result, rwc, data

# ---- Operations -------------------------------------------------------------

def verify_embedded_only(jl):
    """VERIFY_CCFG_SECTOR cmd=0x11, checkExpCrcs=0: just validates CCFG
    internal consistency. Should succeed on a valid chip."""
    hdr = 0x00000011
    return cmd(jl, hdr, params=(0, 0, 0, 0))

def verify_with_expected(jl, exp_boot, exp_central, exp_userrec, exp_debug,
                         skip_userrec=False):
    """VERIFY_CCFG_SECTOR with checkExpCrcs=1, all 4 expected CRCs checked."""
    hdr = 0x00000011 | (1 << 16)
    if skip_userrec:
        hdr |= (1 << 17)
    return cmd(jl, hdr, params=(exp_boot & 0xFFFFFFFF,
                                 exp_central & 0xFFFFFFFF,
                                 exp_userrec & 0xFFFFFFFF,
                                 exp_debug & 0xFFFFFFFF))

def get_user_rec(jl):
    """GET_CCFG_USER_REC cmd=0x04: returns 128 bytes; last 4 bytes are the
    stored userRecord.crc32."""
    result, wc, data = cmd(jl, 0x00010004)
    if result != 0 or wc < 32:
        return None
    return b"".join(struct.pack("<I", w) for w in data)

# ---- Main -------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="SACI CCFG verifier.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--selftest", action="store_true",
                   help="Read user record via SACI, compute its CRC with both "
                        "reflected and non-reflected variants, print which "
                        "matches the stored CRC. Does NOT modify the chip.")
    g.add_argument("--test", metavar="CCFG.BIN",
                   help="Treat CCFG.BIN (2048 bytes) as a candidate CCFG; "
                        "compute all 4 part CRCs offline; send to oracle; "
                        "print whether CCFG matches the chip's stored CCFG.")
    ap.add_argument("--known-urec-crc", default=None,
                    help="Override userRec expected CRC (hex). If unset and "
                         "--test is used, the CRC comes from the test file.")
    ap.add_argument("--variant", choices=["zlib","plain","auto"], default="auto",
                    help="CRC32 variant. Default 'auto' uses selftest result "
                         "from last run; fall back to zlib.")
    args = ap.parse_args()

    jl = setup_jlink()
    arm(jl)

    # Sanity: embedded-only verify must succeed on a valid CCFG chip.
    result, _, _ = verify_embedded_only(jl)
    print(f"[embedded-only verify] result=0x{result:02X} {rc(result)}")
    if result != 0:
        print("  CCFG is not reporting internally valid. Check chip state before trusting any CRC results.")

    if args.selftest:
        urec128 = get_user_rec(jl)
        if urec128 is None:
            print("  GET_CCFG_USER_REC failed; cannot selftest.")
            sys.exit(1)
        urec_data = urec128[:USERREC_DATA_LEN]        # first 124 bytes
        stored_crc = struct.unpack("<I", urec128[USERREC_DATA_LEN:USERREC_DATA_LEN+4])[0]
        c_zlib  = crc32_zlib(urec_data)
        c_plain = crc32_plain(urec_data)
        print(f"[selftest] userRec stored CRC = 0x{stored_crc:08X}")
        print(f"           zlib(IEEE 802.3)   = 0x{c_zlib:08X}   {'MATCH' if c_zlib==stored_crc else 'no match'}")
        print(f"           plain MSB-first    = 0x{c_plain:08X}   {'MATCH' if c_plain==stored_crc else 'no match'}")
        if c_zlib == stored_crc:
            print("  -> use --variant zlib for --test")
        elif c_plain == stored_crc:
            print("  -> use --variant plain for --test")
        else:
            print("  -> neither matches; CRC variant is something else. Candidate testing is NOT reliable.")
        jl.close()
        return

    # --test path
    with open(args.test, "rb") as f:
        buf = f.read()
    if len(buf) != CCFG_SIZE:
        print(f"[err] CCFG file must be exactly {CCFG_SIZE} bytes, got {len(buf)}")
        sys.exit(1)

    crc_fn = crc32_zlib if args.variant == "zlib" else crc32_plain
    # 'auto' default -> zlib (safest guess; verify with --selftest first)
    if args.variant == "auto":
        crc_fn = crc32_zlib

    boot_data   = buf[BOOTCFG_DATA_OFS   : BOOTCFG_DATA_OFS   + BOOTCFG_DATA_LEN]
    central_data= buf[CENTRAL_DATA_OFS   : CENTRAL_DATA_OFS   + CENTRAL_DATA_LEN]
    urec_data   = buf[USERREC_DATA_OFS   : USERREC_DATA_OFS   + USERREC_DATA_LEN]
    debug_data  = buf[DEBUGCFG_DATA_OFS  : DEBUGCFG_DATA_OFS  + DEBUGCFG_DATA_LEN]

    boot_crc    = crc_fn(boot_data)
    central_crc = crc_fn(central_data)
    urec_crc    = crc_fn(urec_data)
    debug_crc   = crc_fn(debug_data)

    if args.known_urec_crc is not None:
        urec_crc = int(args.known_urec_crc, 16)

    print(f"[candidate CRCs] boot=0x{boot_crc:08X}  central=0x{central_crc:08X}  "
          f"urec=0x{urec_crc:08X}  debug=0x{debug_crc:08X}")

    result, _, _ = verify_with_expected(jl, boot_crc, central_crc, urec_crc, debug_crc)
    print(f"[VERIFY_CCFG_SECTOR] result=0x{result:02X} {rc(result)}")
    if result == 0x00:
        print("  ** MATCH ** Candidate CCFG matches chip's stored CCFG for ALL four parts.")
    elif result == 0x87:
        print("  MISMATCH on at least one part. Oracle does not say which.")
        print("  (If --selftest said zlib and you used plain, or vice-versa, that alone would MISMATCH all 4.)")
    else:
        print("  Unexpected result; check restrictions (allowFlashVerify) and command encoding.")

    jl.close()

if __name__ == "__main__":
    main()

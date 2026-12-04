#!/usr/bin/env python3
# ccfg_tool.py - interactive CC2340R5 CCFG builder + flasher ("a Python SysConfig")
#
# Purpose: on a BLANK/ERASED CC2340R5, build a CRC-correct CCFG image with the
# debug-relevant fields you choose, flash it (optionally with a tiny stub app),
# reset, and probe whether debug/AHB-AP comes up. For authorized testing of
# CCFG.permissions.allowDebugPort and CCFG.debugCfg.authorization on your OWN part.
#
# ============================= LAYOUT (reverse-engineered) =============================
# Everything below was taken from the CC2340 boot ROM and TI's hw_ccfg.h, verified:
#   CCFG @ 0x4E020000, size 0x800.
#   Boot validator CCFG_ValidateCrcSections (ROM @0x0f000fb8) checks THREE CRC parts;
#   the full CCFG is 4 contiguous [data|crc32] parts (zlib CRC-32, init/xor 0xFFFFFFFF,
#   poly 0xEDB88320 == Python zlib.crc32):
#     bootCfg   data[0x000:0x00C]  crc@0x00C   (pBldrVtor, bldrParam, pAppVtor)
#     central   data[0x010:0x74C]  crc@0x74C   (permissions, misc, flashProt, hwInitCopyList)
#     userRec   data[0x750:0x7CC]  crc@0x7CC   (NOT checked at boot; checked by SACI VERIFY)
#     debugCfg  data[0x7D0:0x7FC]  crc@0x7FC   (authorization, allowBldr, pwdId, pwdHash)
#   If ANY checked CRC is wrong the ROM treats CCFG as INVALID -> falls back to blank
#   default = debug FULLY OPEN. So you cannot just poke bytes; the CRCs must be right.
#
#   permissions word @0x18  (hw_ccfg.h: 8 x 4-bit nibbles, 0xA = ALLOW):
#     [3:0] allowReturnToFactory  [7:4] allowFakeStby     [11:8]  allowToolsClientMode
#     [15:12] allowChipErase      [19:16] allowFlashProgram [23:20] allowFlashVerify
#     [27:24] allowEnergyTrace    [31:28] allowDebugPort
#   misc word @0x1C: [2:0] saciTimeoutExp (timeout=(2^exp)*64ms, 0=infinite), [3] saciTimeoutOverride
#   flashProt @0x20/0x24/0x28 (1=protect) ; keep 0 so the CCFG sector stays erasable
#   hwInitCopyList @0x40: first word 0x00000000 terminates it (empty = safe)
#   debugCfg @0x7D0: authorization(1)@0x7D0, allowBldr(1)@0x7D1, res(2), pwdId(8)@0x7D4,
#                    pwdHash(32,SHA256(password))@0x7DC, crc32@0x7FC
#     authorization: 0x5A=OPEN  0xA5=REQ_PASSWORD  0x00=FORBID (any other = forbid)
#
# ============================= SAFETY =============================
# Recoverable as long as you DO NOT (a) write-protect the CCFG sector and (b) keep
# allowChipErase = ALLOW. This tool enforces both: permissions base is 0xAAAAAAAA
# (all allow) and only the allowDebugPort nibble is changed; flashProt is left 0.
# Recovery = chip-erase. BUT if you set allowDebugPort=FORBID, a normal SWD attach
# dies after boot: you then recover only via connect-under-reset within the ~1s SACI
# boot window (mass_erase(recover=True)) or your SACI client's ERASE_CHIP.
#
# Requires: pip install pylink-square   (SEGGER J-Link + its DLL)
# ======================================================================================

import sys, struct, zlib, hashlib

CCFG_ADDR = 0x4E020000
CCFG_SIZE = 0x800
APP_ADDR  = 0x00000000
DEVICE    = "CC2340R5"

# (data_start, data_len, crc_offset) for the four CCFG parts
CRC_PARTS = [(0x000, 0x00C, 0x00C),
             (0x010, 0x73C, 0x74C),
             (0x750, 0x07C, 0x7CC),
             (0x7D0, 0x02C, 0x7FC)]

PERM_ALL_ALLOW = 0xAAAAAAAA          # every permission nibble = 0xA (ALLOW)
AUTH = {"open": 0x5A, "password": 0xA5, "forbid": 0x00}

# ----------------------------------------------------------------------------------
# CCFG image builder
# ----------------------------------------------------------------------------------
class Ccfg:
    def __init__(self):
        self.allow_debug_port = True       # permissions[31:28]: True->0xA, False->0x0
        self.authorization    = "open"     # open | password | forbid
        self.password         = b""        # raw bytes; SHA-256 -> pwdHash when 'password'
        self.pwd_id           = b"\x00" * 8
        self.allow_bldr_dbg   = False      # debugCfg.allowBldr (0xA5/0x00)
        self.p_app_vtor       = 0xFFFFFFFF # 0xFFFFFFFF=no app; else app vector-table addr
        self.saci_timeout_exp = 4          # 4 -> (2^4)*64ms = ~1s so policy actually applies

    def permissions_word(self):
        w = PERM_ALL_ALLOW
        nib = 0xA if self.allow_debug_port else 0x0
        return (w & 0x0FFFFFFF) | (nib << 28)

    def build(self):
        if self.authorization not in AUTH:
            raise ValueError("authorization must be one of %s" % list(AUTH))
        b = bytearray(b"\xFF" * CCFG_SIZE)

        # --- bootCfg [0x00:0x0C] ---
        struct.pack_into("<I", b, 0x00, 0xFFFFFFFF)          # pBldrVtor = undef (no custom bootloader)
        struct.pack_into("<I", b, 0x04, 0xFFFFFFFF)          # bldrParam
        struct.pack_into("<I", b, 0x08, self.p_app_vtor)     # pAppVtor

        # --- central [0x10:0x74C] : zero-fill (hwInitCopyList@0x40 -> empty/terminated) ---
        for i in range(0x10, 0x74C):
            b[i] = 0x00
        struct.pack_into("<I", b, 0x18, self.permissions_word())                 # permissions
        misc = (self.saci_timeout_exp & 0x7) | (1 << 3)                          # exp + override FCFG
        struct.pack_into("<I", b, 0x1C, misc)                                    # misc
        # flashProt @0x20/0x24/0x28 and chipEraseRetain @0x30/0x34 stay 0 (nothing protected)

        # --- userRecord [0x750:0x7CC] : leave blank (0xFF) ---
        for i in range(0x750, 0x7CC):
            b[i] = 0xFF

        # --- debugCfg [0x7D0:0x7FC] ---
        b[0x7D0] = AUTH[self.authorization]                                      # authorization
        b[0x7D1] = 0xA5 if self.allow_bldr_dbg else 0x00                         # allowBldr
        b[0x7D2] = 0x00; b[0x7D3] = 0x00                                         # res0[2]
        b[0x7D4:0x7DC] = (self.pwd_id + b"\x00" * 8)[:8]                         # pwdId
        if self.authorization == "password":
            if not self.password:
                raise ValueError("authorization=password but no password set")
            b[0x7DC:0x7FC] = hashlib.sha256(self.password).digest()             # pwdHash
        else:
            for i in range(0x7DC, 0x7FC):
                b[i] = 0xFF

        # --- compute the four CRC-32s ---
        for ds, dl, co in CRC_PARTS:
            struct.pack_into("<I", b, co, zlib.crc32(bytes(b[ds:ds + dl])) & 0xFFFFFFFF)
        return bytes(b)

    def summary(self):
        p = self.permissions_word()
        lines = [
            "  permissions      = 0x%08X  (allowDebugPort=%s, allowChipErase=ALLOW)"
            % (p, "ALLOW" if self.allow_debug_port else "FORBID"),
            "  debugCfg.auth    = 0x%02X   (%s)" % (AUTH[self.authorization], self.authorization),
            "  allowBldr(dbg)   = %s" % ("ALLOW" if self.allow_bldr_dbg else "FORBID"),
            "  pAppVtor         = 0x%08X %s" % (self.p_app_vtor,
                                               "(no app)" if self.p_app_vtor == 0xFFFFFFFF else ""),
            "  saciTimeout      = ~%d ms" % ((2 ** self.saci_timeout_exp) * 64),
        ]
        if self.authorization == "password":
            lines.append("  pwdHash          = SHA256(%r)" % self.password)
        return "\n".join(lines)


# Minimal stub application: vector table + { wfi; b . } at APP_ADDR.
# Use it so there is a "running application" to test post-boot SWD persistence.
def stub_app():
    sp    = 0x20007F00                         # top of SRAM
    reset = (APP_ADDR + 0x08) | 1              # entry at 0x08, Thumb
    return struct.pack("<II", sp, reset) + bytes([0x30, 0xBF, 0xFE, 0xE7])  # wfi; b .


# ----------------------------------------------------------------------------------
# Target I/O (pylink / J-Link)
# ----------------------------------------------------------------------------------
class Target:
    def __init__(self, device=DEVICE, speed=4000):
        import pylink
        self.pylink = pylink
        self.device = device
        self.speed = speed
        self.jl = pylink.JLink()

    def open(self, under_reset=False):
        self.jl.open()
        self.jl.set_tif(self.pylink.enums.JLinkInterfaces.SWD)
        if under_reset:
            # connect-under-reset: catch the boot/SACI window on a locked part
            try:
                self.jl.set_reset_pin_low()
            except Exception:
                pass
        self.jl.connect(self.device, speed=self.speed)
        if under_reset:
            try:
                self.jl.set_reset_pin_high()
            except Exception:
                pass
        info = self.jl.core_id()
        print("[+] connected: core id = 0x%08X" % info)
        return True

    def mass_erase(self, recover=False):
        if recover:
            print("[*] recovery erase (connect-under-reset, catch SACI boot window)...")
            self.open(under_reset=True)
        print("[*] erasing chip...")
        self.jl.erase()
        print("[+] erase done")

    def flash(self, ccfg_bytes, app_bytes=None):
        if app_bytes:
            print("[*] flashing stub app (%d B) @ 0x%08X" % (len(app_bytes), APP_ADDR))
            self.jl.flash_write(APP_ADDR, list(app_bytes))
        print("[*] flashing CCFG (%d B) @ 0x%08X" % (len(ccfg_bytes), CCFG_ADDR))
        self.jl.flash_write(CCFG_ADDR, list(ccfg_bytes))
        back = bytes(self.jl.memory_read8(CCFG_ADDR, len(ccfg_bytes)))
        if back == ccfg_bytes:
            print("[+] CCFG verified (readback matches)")
        else:
            print("[!] CCFG readback MISMATCH (write-protected? wrong loader?)")

    def probe_after_reset(self):
        """Reset and report what debug came up. AHB-AP success => authorization open/authed."""
        print("\n[*] reset + probe...")
        try:
            self.jl.reset(halt=True)
        except Exception as e:
            print("[!] reset/halt FAILED (%s) -> AHB-AP likely closed (authorization=forbid"
                  " or port disabled)" % e)
            return
        try:
            boota = self.jl.memory_read32(0x40000034, 1)[0]      # PMCTL.BOOTSTA via AHB-AP
            perm  = self.jl.memory_read32(0x4E020018, 1)[0]      # CCFG.permissions readback
            print("[+] AHB-AP OK. BOOTSTA=0x%02X  CCFG.permissions=0x%08X" % (boota & 0xFF, perm))
            print("    BOOTSTA 0xC0/0xC1/0xC2 => reached app handoff with debug open/allowed")
        except Exception as e:
            print("[!] memory read FAILED after halt (%s) -> AHB-AP closed" % e)

    def close(self):
        try:
            self.jl.close()
        except Exception:
            pass


# ----------------------------------------------------------------------------------
# Interactive menu
# ----------------------------------------------------------------------------------
def ask(prompt, default):
    r = input("%s [%s]: " % (prompt, default)).strip()
    return r if r else default

def interactive():
    cfg = Ccfg()
    print("=== CC2340R5 CCFG tool ===  (blank part only; keeps chip-erase recovery open)\n")
    cfg.allow_debug_port = ask("allowDebugPort (allow/forbid)", "allow").lower().startswith("a")
    cfg.authorization    = ask("authorization (open/password/forbid)", "open").lower()
    if cfg.authorization not in AUTH:
        cfg.authorization = "open"
    if cfg.authorization == "password":
        cfg.password = ask("debug password (ASCII)", "password").encode()
    use_app = ask("flash a stub app so there is something to run (y/n)", "y").lower().startswith("y")
    app = stub_app() if use_app else None
    if use_app:
        cfg.p_app_vtor = APP_ADDR

    img = cfg.build()
    print("\n--- CCFG to flash ---")
    print(cfg.summary())
    print("  image CRCs: bootCfg=0x%08X central=0x%08X userRec=0x%08X debugCfg=0x%08X"
          % tuple(struct.unpack_from("<I", img, co)[0] for _, _, co in CRC_PARTS))
    if not cfg.allow_debug_port:
        print("\n  !! allowDebugPort=FORBID: after reset, normal SWD attach will DIE post-boot.")
        print("     Recover with:  python ccfg_tool.py recover")
    if ask("\nwrite blank image to ./ccfg.bin and flash now? (flash/save/abort)", "save").lower() == "abort":
        return
    open("ccfg.bin", "wb").write(img)
    print("[+] wrote ccfg.bin")

    if ask("connect J-Link and flash? (y/n)", "n").lower().startswith("y"):
        t = Target(speed=50)
        t.open()
        t.mass_erase()
        t.flash(img, app)
        t.probe_after_reset()
        t.close()

def main():
    if len(sys.argv) > 1 and sys.argv[1] == "recover":
        # J-Link 'erase' needs AHB-AP (RAM flashloader) and FAILS once debug is closed.
        # The reliable recovery is the ROM's SACI ERASE_CHIP over SEC-AP:
        print("Recovery of a debug-locked part needs SACI ERASE_CHIP (no AHB-AP), not J-Link erase:")
        print("    cd jlink && gcc -o cc2340_saci cc2340_saci.c -L<JLINK> -ljlinkarm -Wl,-rpath,<JLINK>")
        print("    ./cc2340_saci erase        # then power-cycle the board")
        print("Attempting J-Link connect-under-reset erase anyway (only works if AHB-AP is still up)...")
        try:
            t = Target(); t.mass_erase(recover=True); t.probe_after_reset(); t.close()
        except Exception as e:
            print("[!] J-Link erase failed (expected on a locked part): %s" % e)
            print("    -> use the SACI client above.")
        return
    interactive()

if __name__ == "__main__":
    main()

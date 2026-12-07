#!/usr/bin/env python3
# fcfg_dump.py - enter tools-client (SACI 0x17) AHB and dump the full FCFG
# region 0x4E000000..0x4E0003FF.  Also sweeps a few CSW access-size variants
# in case the tools-client isolation is width-dependent, and prints
# calibration reads from ROM + CCFG so we can tell a 0 from a fault.
#
# Prior partial attempt (fcfg_read.py) read only 0x4E0003C0 and saw 0, but
# never confirmed the isolation is BLANKET across FCFG.  If any word in the
# 1024-byte region comes back nonzero under tools-client, the region is
# *not* isolated; if every word is 0, the isolation observation holds.
import time, sys, struct, pylink

DP_ABORT, DP_CTRLSTAT, DP_SELECT = 0, 1, 2
SEC_RST = 0x02000010
SEC_MB  = 0x02000000
AHB_B0  = 0x00000000
AHB_BF  = 0x000000F0
TXD, TXCTL, RXD, RXCTL = 0, 1, 2, 3

# CSW variants to try: {name: value}.  All use AddrInc=off, DbgSwEnable=1,
# Prot=master-debug.  Only the SIZE field (bits [2:0]) and the HPROT top
# bits differ.  TI's own tooling uses 0x23000002 (word, incr off).
CSW_VARIANTS = {
    "word    (CSW=0x23000002)": 0x23000002,
    "halfword(CSW=0x23000001)": 0x23000001,
    "byte    (CSW=0x23000000)": 0x23000000,
    "word+NS (CSW=0x63000002)": 0x63000002,  # non-secure prot, in case
    "word+pr0(CSW=0x03000002)": 0x03000002,  # minimal prot
}

jl = pylink.JLink(); jl.open()
jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)

def dpup():
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT,   0x1E,       ap=False)
    jl.coresight_write(DP_CTRLSTAT,0x50000000, ap=False)
    for _ in range(200):
        if (jl.coresight_read(DP_CTRLSTAT, ap=False) & 0xA0000000) == 0xA0000000:
            break

def apw(r,v): jl.coresight_write(r,v,ap=True)
def apr(r):   return jl.coresight_read(r,ap=True)
def sel(s):   jl.coresight_write(DP_SELECT,s,ap=False)

def arm():
    dpup(); sel(SEC_RST)
    try: apw(2,0x5C)
    except Exception: pass
    time.sleep(0.05); dpup(); sel(SEC_MB)
    for _ in range(16):
        if apr(RXCTL)&1: apr(RXD)
        else: break

def send(w,first):
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    apw(TXCTL, 0x02 if first else 0x00); apw(TXD,w)

def recv_full():
    for _ in range(400000):
        if apr(RXCTL)&1: break
    hdr=apr(RXD); dwc=(hdr>>24)&0xff; data=[]
    for _ in range(dwc):
        for _ in range(400000):
            if apr(RXCTL)&1: break
        data.append(apr(RXD))
    return hdr,data

def cmd(first,params=()):
    send(first,True)
    for p in params: send(p,False)
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    return recv_full()

def enter_ahb():
    arm()
    hdr,_ = cmd(0x00000017)
    print("TOOLS_CLIENT(0x17) res=0x%02X" % ((hdr>>16)&0xff), flush=True)
    for _ in range(40):
        jl.coresight_write(DP_ABORT,   0x1E,       ap=False)
        jl.coresight_write(DP_CTRLSTAT,0x50000000, ap=False)
        sel(AHB_BF); idr=apr(3); sel(AHB_B0)
        if idr == 0x84770001: break
        time.sleep(0.02)
    print("AHB IDR = 0x%08X %s" % (idr, "OPEN" if idr==0x84770001 else "CLOSED"),
          flush=True)
    return idr == 0x84770001

def mr(a):
    try:
        apw(1, a)
        _ = apr(3)          # discard first (posted) read
        return apr(3) & 0xFFFFFFFF
    except Exception:
        return None

def dump_region(name, start, length, csw, max_print=None):
    """Dump 'length' bytes starting at 'start' and report:
       - how many u32s read back,
       - how many of those were nonzero,
       - the first nonzero, last nonzero, and (optionally) a hexdump.
       csw: AHB-AP CSW value for this pass (sets the access size/mode).
    """
    sel(AHB_B0); apw(0, csw)
    words = length // 4
    data = []
    nz_count = 0; first_nz = None; last_nz = None
    faults = 0
    for i in range(words):
        v = mr(start + 4*i)
        if v is None:
            faults += 1; data.append(None); continue
        data.append(v)
        if v != 0:
            nz_count += 1
            if first_nz is None: first_nz = (start+4*i, v)
            last_nz = (start+4*i, v)
    total_valid = words - faults
    print("  %s @0x%08X len=%d words  valid=%d  nonzero=%d  faults=%d"
          % (name, start, words, total_valid, nz_count, faults), flush=True)
    if first_nz: print("     first_nz 0x%08X = 0x%08X" % first_nz, flush=True)
    if last_nz  and last_nz != first_nz:
        print("     last_nz  0x%08X = 0x%08X" % last_nz, flush=True)
    if max_print:
        for i in range(0, min(max_print, words), 4):
            row = []
            for j in range(4):
                v = data[i+j] if i+j < words else None
                row.append("????????" if v is None else "%08X" % v)
            print("     0x%08X: %s" % (start + 4*i, " ".join(row)), flush=True)
    return data

def main():
    if not enter_ahb():
        print("AHB did not open; abort.", flush=True); jl.close(); return

    print()
    print("=== CALIBRATION: non-isolated region must read correctly ===", flush=True)
    sel(AHB_B0); apw(0, 0x23000002)
    rom0 = mr(0x0F000000)
    print("  ROM[0x0F000000] = 0x%08X   (expect 0x20000400)" % (rom0 or 0), flush=True)
    rom1 = mr(0x0F000004)
    print("  ROM[0x0F000004] = 0x%08X" % (rom1 or 0), flush=True)
    sram0 = mr(0x20000000)
    print("  SRAM[0x20000000]= 0x%08X" % (sram0 or 0), flush=True)

    print()
    print("=== FULL FCFG DUMP (0x4E000000..0x4E0003FF) across CSW variants ===", flush=True)
    for name, csw in CSW_VARIANTS.items():
        print()
        print(" variant: %s" % name, flush=True)
        dump_region("FCFG", 0x4E000000, 0x400, csw, max_print=16)

    print()
    print("=== Comparison: CCFG same sweep (also isolated under tools-client) ===", flush=True)
    for name, csw in CSW_VARIANTS.items():
        print(" variant: %s" % name, flush=True)
        dump_region("CCFG", 0x4E020000, 0x80, csw, max_print=8)

    print()
    print("=== Known-SACI-relayed FCFG words (control: these DO come back nonzero) ===", flush=True)
    arm()
    hdr,die = cmd(0x00000003)
    print("  GET_DIE_ID (0x03) res=0x%02X  @0x4E000068: %s"
          % (((hdr>>16)&0xff), ["0x%08X"%d for d in die]), flush=True)
    hdr,tid = cmd(0x00000002)
    print("  GET_TEST_ID(0x02) res=0x%02X  @0x4E0003E4: %s"
          % (((hdr>>16)&0xff), ["0x%08X"%d for d in tid]), flush=True)

    jl.close()

if __name__ == "__main__":
    main()

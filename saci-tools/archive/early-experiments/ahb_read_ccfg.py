#!/usr/bin/env python3
# ahb_read_ccfg.py - read the CCFG sector back over AHB-AP (true byte-level verify).
#
# WHY THIS EXISTS: SACI flash-verify (0x11) only returns CRC pass/fail, it "never
# returns any flash contents" (TRM 8.3.2.3). To read the actual CCFG bytes you need
# AHB-AP, which the ROM enables EARLY in boot (Boot_Main_ValidateApplyConfig@0f00072c
# Site 1 @0f00078c) gated ONLY by CheckPermission(0x1c) = merged FCFG&CCFG debug-allow.
# This is INDEPENDENT of SACI: SEC-AP/CFG-AP (the SACI door) is enabled unconditionally
# at boot entry; AHB-AP is enabled separately iff allowDebugPort=ALLOW. So on a
# debug-allowed part AHB-AP is open even while the ROM parks in the SACI loop -- that
# is exactly how J-Link accesses memory on an open part. There is NO quiet-boot dance.
#
# USAGE: just power the target (Pico) and reconnect normally, then run this.
#   IDR == 0x84770001 -> AHB-AP open: debug came up (CCFG allowDebugPort honored).
#   IDR == 0x00000000 -> firewalled: CCFG is NOT being seen as debug-allowed, i.e. the
#     SACI 0x0C program did not land a valid CCFG (this is the real test of the flash,
#     NOT a probe/SACI artifact).
#
# Usage: python3 ahb_read_ccfg.py [ccfg_file_to_diff]   (plain python3, NOT -I)
import sys, struct, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
CCFG_ADDR=0x4E020000; CCFG_LEN=0x800
AHB_BANK0=0x00000000      # APSEL 0, APBANKSEL 0 : MEM-AP CSW/TAR/DRW
AHB_BANKF=0x000000F0      # APSEL 0, APBANKSEL F : IDR @0xFC
CSW_WORD=0x23000002       # DbgSwEnable|Prot, Size=word, AddrInc=off (set TAR each word)
jl=pylink.JLink(); jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)
def dpup():
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT,0x1E,ap=False)
    jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
    for _ in range(200):
        if (jl.coresight_read(DP_CTRLSTAT,ap=False)&0xA0000000)==0xA0000000: break
def sel(s): jl.coresight_write(DP_SELECT,s,ap=False)
def apr(r): return jl.coresight_read(r,ap=True)
def apw(r,v): jl.coresight_write(r,v,ap=True)
def main():
    dpup()
    sel(AHB_BANKF); idr=apr(3); sel(AHB_BANK0)
    print("AHB-AP IDR = 0x%08X  (%s)"%(idr,
          "OPEN" if idr==0x84770001 else "FIREWALLED/closed - boot window disturbed or debug not open" if idr==0 else "unexpected"))
    if idr!=0x84770001:
        print("-> power-cycle target with SWD idle (Pico 'C'), then rerun."); jl.close(); return
    apw(0,CSW_WORD)
    data=bytearray()
    for off in range(0,CCFG_LEN,4):
        apw(1,CCFG_ADDR+off)
        data+=struct.pack('<I',apr(3)&0xFFFFFFFF)
    print("read %d bytes @0x%08X"%(len(data),CCFG_ADDR))
    print("  bootCfg.crc@0x0C=0x%08X central.crc@0x74C=0x%08X debug.auth@0x7D0=0x%02X debug.crc@0x7FC=0x%08X"%(
          struct.unpack_from('<I',data,0x0C)[0],struct.unpack_from('<I',data,0x74C)[0],
          data[0x7D0],struct.unpack_from('<I',data,0x7FC)[0]))
    if len(sys.argv)>1:
        ref=open(sys.argv[1],'rb').read(); ref=(ref+b'\xff'*(CCFG_LEN-len(ref)))[:CCFG_LEN]
        diffs=[i for i in range(CCFG_LEN) if data[i]!=ref[i]]
        if not diffs: print("DIFF vs %s: IDENTICAL (%d bytes)"%(sys.argv[1],CCFG_LEN))
        else:
            print("DIFF vs %s: %d byte(s) differ, first 16 offsets: %s"%(sys.argv[1],len(diffs),
                  ["0x%03X"%d for d in diffs[:16]]))
    out="ccfg_readback.bin"
    open(out,'wb').write(data); print("saved readback -> %s"%out)
    jl.close()
if __name__=="__main__": main()

#!/usr/bin/env python3
# bootstate_read.py - read the ROM's live BootState (SRAM 0x20000430) via tools-client AHB
# to see WHY the app-debug AHB gate fails for a DBGOPEN CCFG. The gate (Boot_ApplyCCFG) is
#   BootState[0x10]==0x55  AND  CheckPermission(0x20).
# BootState[0x10] (auth flag) and BootState[1] (CCFG valid) are NOT touched by cmd 0x17, so
# they read the real boot-time values. (BootState+0xC permission word IS clobbered to 0x10 by
# 0x17, so it is not the boot-time value.) Run with ccfg_open.bin already flashed.
import sys, time, struct, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
CFG_AP=0x01000000; AHB_B0=0x00000000; AHB_BF=0x000000F0
TXD,TXCTL,RXD,RXCTL=0,1,2,3
BS=0x20000430; CSW=0x23000002
jl=pylink.JLink(); jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)
def dpup():
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT,0x1E,ap=False); jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
    for _ in range(200):
        if (jl.coresight_read(DP_CTRLSTAT,ap=False)&0xA0000000)==0xA0000000: break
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
    apw(TXCTL,0x02 if first else 0x00); apw(TXD,w)
def recv(dl=0.8):
    t=time.time()+dl
    while time.time()<t:
        if apr(RXCTL)&1: break
    else: return None
    return apr(RXD)
def cmd(fw):
    send(fw,True)
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    return recv()
def mr(a):
    apw(1,a); apr(3); return apr(3)&0xFFFFFFFF
def main():
    arm(); h=cmd(0x00000017)
    print("TOOLS_CLIENT(0x17) res=0x%02X"%(((h or 0)>>16)&0xff),flush=True)
    idr=0
    for _ in range(40):
        jl.coresight_write(DP_ABORT,0x1E,ap=False); jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
        sel(AHB_BF); idr=apr(3); sel(AHB_B0)
        if idr==0x84770001: break
        time.sleep(0.02)
    print("AHB IDR=0x%08X"%idr,flush=True)
    if idr!=0x84770001: jl.close(); return
    sel(AHB_B0); apw(0,CSW)
    data=bytearray()
    for off in range(0,0x40,4): data+=struct.pack('<I',mr(BS+off))
    print("BootState @0x%08X:"%BS,flush=True)
    for off in range(0,0x40,16):
        print("  +0x%02X: %s"%(off,' '.join('%02X'%b for b in data[off:off+16])),flush=True)
    print("--- decoded ---",flush=True)
    print("  [0x00] status/validFCFG = 0x%02X"%data[0x00],flush=True)
    print("  [0x01] CCFG valid        = 0x%02X  (1 = CCFG CRCs OK at boot)"%data[0x01],flush=True)
    print("  [0x0C] perm word (CLOBBERED to 0x10 by 0x17) = 0x%08X"%struct.unpack_from('<I',data,0x0C)[0],flush=True)
    print("  [0x10] AUTH FLAG         = 0x%08X  (0x55 = DEBUG AUTHORIZED; 0xA2 = not)"%struct.unpack_from('<I',data,0x10)[0],flush=True)
    print("  [0x14] tools/flashless   = 0x%08X  (0x55 set by 0x17)"%struct.unpack_from('<I',data,0x14)[0],flush=True)
    jl.close()
if __name__=="__main__": main()

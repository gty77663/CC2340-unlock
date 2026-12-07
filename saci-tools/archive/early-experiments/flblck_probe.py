#!/usr/bin/env python3
# flblck_probe.py - after tools-client opens AHB on a BLANK part, test whether the flash
# isolation (VIMS.FLBLCK @0x40024100 bit0) can be CLEARED over AHB-AP to re-expose flash.
# If flash reads flip from 0/fault to 0xFFFFFFFF (erased) after writing FLBLCK=0, the
# isolation is software-clearable -> no glitch needed for tools-client-capable targets.
import sys, time, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
CFG_AP=0x01000000; AHB_B0=0x00000000; AHB_BF=0x000000F0
TXD,TXCTL,RXD,RXCTL=0,1,2,3
FLBLCK=0x40024100; CSW=0x23000002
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
# MEM-AP helpers (AHB bank0)
def mem_setup(): sel(AHB_B0); apw(0,CSW)
def mr(a):
    apw(1,a)
    try: apr(3); return apr(3)&0xFFFFFFFF   # posted: discard first, take second
    except Exception as e: return "FAULT(%s)"%e
def mw(a,v): apw(1,a); apw(3,v)
def main():
    arm()
    h=cmd(0x00000017)
    print("TOOLS_CLIENT(0x17) res=0x%02X"%(((h or 0)>>16)&0xff),flush=True)
    # bring up AHB
    idr=0
    for _ in range(40):
        jl.coresight_write(DP_ABORT,0x1E,ap=False); jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
        sel(AHB_BF); idr=apr(3); sel(AHB_B0)
        if idr==0x84770001: break
        time.sleep(0.02)
    print("AHB IDR=0x%08X %s"%(idr,"OPEN" if idr==0x84770001 else "closed -> abort"),flush=True)
    if idr!=0x84770001: jl.close(); return
    mem_setup()
    print("ROM @0x0F000000 = 0x%08X (sanity, should be 0x20000400)"%(mr(0x0F000000) if isinstance(mr(0x0F000000),int) else 0),flush=True)
    print("--- BEFORE clearing FLBLCK ---",flush=True)
    print("  FLBLCK(0x40024100) = %s"%fmt(mr(FLBLCK)),flush=True)
    print("  FLASH[0x00000000]  = %s"%fmt(mr(0x00000000)),flush=True)
    print("  FLASH[0x00001000]  = %s"%fmt(mr(0x00001000)),flush=True)
    print("  CCFG [0x4E020000]  = %s"%fmt(mr(0x4E020000)),flush=True)
    print("--- writing FLBLCK = 0 ---",flush=True)
    mw(FLBLCK,0x00000000)
    print("  FLBLCK readback    = %s"%fmt(mr(FLBLCK)),flush=True)
    print("--- AFTER clearing FLBLCK ---",flush=True)
    print("  FLASH[0x00000000]  = %s"%fmt(mr(0x00000000)),flush=True)
    print("  FLASH[0x00001000]  = %s"%fmt(mr(0x00001000)),flush=True)
    print("  CCFG [0x4E020000]  = %s"%fmt(mr(0x4E020000)),flush=True)
    jl.close()
def fmt(v): return ("0x%08X"%v) if isinstance(v,int) else str(v)
if __name__=="__main__": main()

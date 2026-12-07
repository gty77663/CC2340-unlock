#!/usr/bin/env python3
# saci_debug_open.py - replicate J-Link/GEL debug-enable to bring up AHB-AP.
#
# GROUND TRUTH (TRM 8.3.2.2.3 EXIT_SACI_HALT + TI cc23xx_xds.gel OnPreTargetConnect):
# To enable AHB-AP you must, in a FRESH SACI session (NO erase / prog_ccfg in it):
#   1. REQ_PWD_ID (0x05)      - enables AHB-AP access if debug is allowed (open)
#   2. [SUBMIT_AUTH 0x06]     - only if password-protected (skipped for auth=open)
#   3. EXIT_SACI_HALT (0x07)  - exit SACI for debug; ROM enters *_WAITLOOP_DBGPROBE
# Then the ROM parks with CFGAP.DEVICESTATUS: BOOTSTA(bits15:8)=0x81(bldr)/0xC1(app),
# AHB-AP-enabled = bit24. Then AHB-AP IDR reads 0x84770001 and the core can be halted.
# EXIT_SACI_HALT returns NOT_ALLOWED(0x86) if erase/prog_ccfg was used this session,
# or if debugging is not allowed -> that was the bug in saci_flash.py's prov flow.
import sys, time, struct, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
CFG_AP=0x01000000; AHB_B0=0x00000000; AHB_BF=0x000000F0
TXD,TXCTL,RXD,RXCTL=0,1,2,3
jl=pylink.JLink(); jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)
def dpup():
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT,0x1E,ap=False)
    jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
    for _ in range(200):
        if (jl.coresight_read(DP_CTRLSTAT,ap=False)&0xA0000000)==0xA0000000: break
def apw(r,v): jl.coresight_write(r,v,ap=True)
def apr(r):   return jl.coresight_read(r,ap=True)
def sel(s):   jl.coresight_write(DP_SELECT,s,ap=False)
def soft_resync():   # clear errors + re-assert debug power WITHOUT a line reset (no SACI re-entry)
    jl.coresight_write(DP_ABORT,0x1E,ap=False)
    jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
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
def recv_full():
    for _ in range(400000):
        if apr(RXCTL)&1: break
    hdr=apr(RXD); dwc=(hdr>>24)&0xff; data=[]
    for _ in range(dwc):
        for _ in range(400000):
            if apr(RXCTL)&1: break
        data.append(apr(RXD))
    return hdr,data
def cmd(first_word, params=()):
    send(first_word,True)
    for p in params: send(p,False)
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    return recv_full()
def devstatus():
    sel(CFG_AP); apr(0); did=apr(0); apr(3); ds=apr(3)   # double-read to flush AP pipeline
    return did,ds
def ahb_idr():
    sel(AHB_BF); apr(3); idr=apr(3); sel(AHB_B0); return idr
def main():
    arm()
    hdr,data=cmd(0x00000005)      # REQ_PWD_ID
    print("REQ_PWD_ID    res=0x%02X dwc=%d data=%s (res 0x00=OPEN, 0x86=forbidden)"%((hdr>>16)&0xff,(hdr>>24)&0xff,["0x%08X"%d for d in data]))
    hdr,data=cmd(0x00000007)      # EXIT_SACI_HALT
    res=(hdr>>16)&0xff
    print("EXIT_SACI_HALT res=0x%02X (0x00=OK ->debug mode, 0x86=NOT_ALLOWED)"%res)
    if res!=0:
        print("  -> refused; cannot open debug this session"); jl.close(); return
    # Host follow-up (TRM 8.3.2.2.3): poll DEVICESTATUS.BOOTSTA with SOFT re-sync only.
    # A line reset (dpup) would re-trigger IceMelter -> BOOT_ENTERED_SACI (0x20), so use
    # soft_resync (ABORT+CTRLSTAT, no line reset). Target: 0xC0 APP_MODE_ENTRY / 0xC1 wait.
    did=0; ds=0
    for i in range(300):
        try: soft_resync(); did,ds=devstatus()
        except Exception: ds=0
        bootsta=(ds>>8)&0xff; ahb=(ds>>24)&1
        if bootsta in (0x81,0xC0,0xC1,0x38) or ahb: break
        time.sleep(0.005)
    print("CFG-AP DEVICEID=0x%08X DEVICESTATUS=0x%08X (after %d polls)"%(did,ds,i+1))
    print("  BOOTSTA=0x%02X (0x81=BLDR_WAIT,0xC1=APP_WAIT,0x38=BOOT_WAIT ->good), AHB-AP-enabled bit24=%d"%((ds>>8)&0xff,(ds>>24)&1))
    idr=ahb_idr()
    print("AHB-AP IDR=0x%08X  %s"%(idr,"OPEN!" if idr==0x84770001 else "closed"))
    jl.close()
if __name__=="__main__": main()

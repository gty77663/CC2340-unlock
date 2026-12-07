#!/usr/bin/env python3
# exit_then_ahb.py - DECISIVE TEST of the ROM model:
#   SACI arm -> REQ_PWD_ID(0x05) -> EXIT_SACI_HALT(0x07) -> IMMEDIATELY read AHB-AP IDR
#   on the SAME DP link with NO line reset / NO soft_resync.
# ROM claim (Boot_ApplyCCFG_FlashProt_Debug@0f001028): once EXIT_SACI_HALT makes the
# mailbox loop return to Boot_Main, the ROM runs forward, sets BOOTSTA=0xC0 and calls
# DbgSS_EnableDebugAP (gated by BootState[0x10]==0x55 && CheckPermission(0x20)). So AHB-AP
# IDR should flip 0x00000000 -> 0x84770001 within a few SWD transactions after EXIT, WITHOUT
# any line reset (a line reset re-triggers IceMelter -> re-enters SACI -> BOOTSTA 0x20).
# Switching DP SELECT between APs is NOT a line reset and must NOT disturb boot.
import sys, time, pylink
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
def ahb_idr():          # read AHB-AP IDR (bankF reg3) then restore bank0. SELECT switch only.
    sel(AHB_BF); v=apr(3); sel(AHB_B0); return v
def cfg_devstatus():    # read CFG-AP DEVICESTATUS (reg3). double-read to flush AP pipeline.
    sel(CFG_AP); apr(3); v=apr(3); return v
def main():
    arm()
    hdr,data=cmd(0x00000005)
    print("REQ_PWD_ID     res=0x%02X dwc=%d (0x00=OPEN)"%((hdr>>16)&0xff,(hdr>>24)&0xff))
    hdr,_=cmd(0x00000007)
    res=(hdr>>16)&0xff
    print("EXIT_SACI_HALT res=0x%02X (0x00=OK)"%res)
    if res!=0:
        print("  refused -> stop"); jl.close(); return
    # Phase A: NO resync at all. Is the DP still ACKing right after EXIT?
    print("--- Phase A: raw, no resync (SELECT switches only) ---")
    try:
        cs=jl.coresight_read(DP_CTRLSTAT,ap=False)
        print("  DP CTRL/STAT=0x%08X (pwrup ack bits 0xA0000000 => 0x%08X)"%(cs,cs&0xA0000000))
    except Exception as e:
        print("  DP CTRL/STAT read exception: %s"%e)
    print("  AHB IDR=0x%08X  DEVICESTATUS=0x%08X"%(ahb_idr(),cfg_devstatus()))
    # Phase B: re-assert debug power ONLY (DP ABORT+CTRLSTAT writes). NO line reset / NO tif init.
    print("--- Phase B: re-assert CDBGPWRUPREQ (no line reset) ---")
    got=False
    for i in range(60):
        try:
            jl.coresight_write(DP_ABORT,0x1E,ap=False)
            jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
            cs=jl.coresight_read(DP_CTRLSTAT,ap=False)
            idr=ahb_idr(); ds=cfg_devstatus()
        except Exception as e:
            print("  [%2d] exception: %s"%(i,e)); time.sleep(0.01); continue
        bs=(ds>>8)&0xff; ahb=(ds>>24)&1
        if i<6 or idr==0x84770001 or ahb or (i%10==0):
            print("  [%2d] CTRLSTAT=0x%08X AHB IDR=0x%08X DEVICESTATUS=0x%08X BOOTSTA=0x%02X AHBen=%d"%(i,cs,idr,ds,bs,ahb))
        if idr==0x84770001 or ahb:
            print("  *** AHB-AP OPENED after EXIT_SACI_HALT (no line reset) ***"); got=True; break
        time.sleep(0.01)
    if not got: print("  AHB never opened without a line reset.")
    jl.close()
if __name__=="__main__": main()

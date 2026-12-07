#!/usr/bin/env python3
# tools_client_ahb.py - open AHB-AP via SACI TOOLS_CLIENT mode (cmd 0x17) on a BLANK part.
# ROM (SACI_ProcessCommand case 0x17): if BootState[10]==allowToolsClientMode (ALLOWED by
# default on a blank/invalid CCFG), sets BootState[0x14]=0x55 + exits SACI; Boot_Main then
# sees BootState[0x14]==0x55 -> DbgSS_EnableDebugAP -> AHB-AP ON, BOOTSTA=0x38, halt. No
# password needed. Flash is isolated (reads 0) but ROM@0x0F000000 and SRAM are readable.
# Run on a BLANK part (erase_saci.py first). plain python3 (NOT -I).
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
def recv_full(dl=0.8):
    t=time.time()+dl
    while time.time()<t:
        if apr(RXCTL)&1: break
    else: return None,[]
    hdr=apr(RXD); dwc=(hdr>>24)&0xff; data=[]
    for _ in range(dwc):
        t=time.time()+dl
        while time.time()<t:
            if apr(RXCTL)&1: break
        data.append(apr(RXD))
    return hdr,data
def cmd(fw):
    send(fw,True)
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    return recv_full()
def ahb_idr(): sel(AHB_BF); v=apr(3); sel(AHB_B0); return v
def cfg_ds():  sel(CFG_AP); apr(3); return apr(3)
def repower():
    jl.coresight_write(DP_ABORT,0x1E,ap=False); jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
def main():
    arm()
    h,_=cmd(0x00000017)   # TOOLS_CLIENT
    print("TOOLS_CLIENT(0x17) res=0x%02X (0x00=OK, 0x86=NOT_ALLOWED)"%(((h or 0)>>16)&0xff),flush=True)
    print("--- probing AHB (re-power, no line reset) ---",flush=True)
    got=False
    for i in range(60):
        try:
            repower(); idr=ahb_idr(); ds=cfg_ds()
        except Exception as e:
            print("  [%2d] exc %s"%(i,e)); time.sleep(0.02); continue
        bs=(ds>>8)&0xff; ahb=(ds>>24)&1
        if i<4 or idr==0x84770001 or ahb or i%10==0:
            print("  [%2d] AHB IDR=0x%08X DEVSTAT=0x%08X BOOTSTA=0x%02X AHBen=%d"%(i,idr,ds,bs,ahb),flush=True)
        if idr==0x84770001 or ahb:
            print("  *** AHB-AP OPEN via tools-client ***",flush=True); got=True; break
        time.sleep(0.02)
    if got:
        # prove it: MEM-AP read ROM @0x0F000000 and SRAM. posted read: set TAR, read DRW twice.
        CSW=0x23000002; sel(AHB_B0); apw(0,CSW)
        def rd(a):
            apw(1,a); apr(3); return apr(3)&0xFFFFFFFF   # double-read (flush posted)
        import struct
        print("  ROM @0x0F000000:",' '.join('%08X'%rd(0x0F000000+4*i) for i in range(4)),flush=True)
        print("  ROM @0x0F000010:",' '.join('%08X'%rd(0x0F000010+4*i) for i in range(4)),flush=True)
        print("  SRAM@0x20000000:",'%08X'%rd(0x20000000),flush=True)
        # dump first 1KB of ROM to compare against the Ghidra image
        out="rom_tc_dump.bin"
        data=bytearray()
        for off in range(0,0x400,4): data+=struct.pack('<I',rd(0x0F000000+off))
        open(out,'wb').write(data); print("  dumped 0x400 ROM bytes -> %s"%out,flush=True)
    else:
        print("  AHB did not open.",flush=True)
    jl.close()
if __name__=="__main__": main()

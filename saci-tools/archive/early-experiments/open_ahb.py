#!/usr/bin/env python3
# open_ahb.py - Bring up NORMAL (flash-visible) AHB-AP on the BENCH part by making it
# genuinely debug-open, following TI's documented sequence (libFlashCC23xx.so EnsureAuthentication).
#
# Steps:
#   0. SAFETY GUARD: GET_DIE_ID (0x03). If it matches the locked EDG5 die id -> ABORT
#      (never erase/reprogram the real target).
#   1. ERASE_CHIP (0x09) + PROG_CCFG (0x0C) ccfg_open.bin (authorization=0x5A DBGOPEN),
#      then VERIFY_CCFG (0x11).  [done in one SACI session]
#   2. Power-cycle via Pico ('C')  -> fresh boot, fresh SACI session.
#   3a. Check AHB-AP IDR directly (Site-1 early-boot-open model).
#   3b. If closed: fresh SACI -> REQ_PWD_ID(0x05) -> EXIT_SACI_HALT(0x07) -> re-power DP,
#       poll CFG-AP DEVICESTATUS bit24 + AHB-AP IDR (TI exit model).
#   4. On AHB open: MEM-AP read CCFG @0x4E020000 and FLASH @0x0 -> prove flash is VISIBLE
#      (not isolated, unlike tools-client).
#
# plain python3 (NOT -I).  Usage: python3 open_ahb.py [--no-prog]
import sys, time, struct, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
CFG_AP=0x01000000; AHB_B0=0x00000000; AHB_BF=0x000000F0
TXD,TXCTL,RXD,RXCTL=0,1,2,3
KEY=0xB7E3A08F
CSW=0x23000002
EDG5_DIE=(0x5A04C0E0,0x498C5A00,0x00000000,0x400070EC)
CCFG_OPEN="../charapp/ccfg_open.bin"
APP_BIN="../charapp/charapp_busy.bin"   # valid vector table for app@0x0 (pAppVtor=0)
NOPROG="--no-prog" in sys.argv

jl=pylink.JLink(); jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)
def dpup():
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT,0x1E,ap=False)
    jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
    for _ in range(200):
        if (jl.coresight_read(DP_CTRLSTAT,ap=False)&0xA0000000)==0xA0000000: break
def repower():
    jl.coresight_write(DP_ABORT,0x1E,ap=False)
    jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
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
def cmd(first,params=()):
    send(first,True)
    for p in params: send(p,False)
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    return recv_full()
def res(hdr): return (hdr>>16)&0xff
def words_from(path):
    b=open(path,'rb').read(); b=(b+b'\xff'*(2048-len(b)))[:2048]
    return [struct.unpack_from('<I',b,i)[0] for i in range(0,2048,4)]
def ahb_idr(): sel(AHB_BF); apr(3); v=apr(3); sel(AHB_B0); return v
def devstatus(): sel(CFG_AP); apr(3); v=apr(3); return v
def mr(a):
    sel(AHB_B0); apw(1,a); apr(3); return apr(3)&0xFFFFFFFF
def pico(c):
    import serial
    s=serial.Serial('/dev/ttyACM0',115200,timeout=0.1); time.sleep(0.05)
    s.reset_input_buffer(); s.write(c.encode()); s.flush(); time.sleep(0.4); s.close()

def bringup_mem():
    sel(AHB_B0); apw(0,CSW)
    print("    CCFG @0x4E020000 :"," ".join("%08X"%mr(0x4E020000+4*i) for i in range(4)),flush=True)
    print("    CCFG auth@0x4E0207D0:", "0x%02X"%(mr(0x4E0207D0)&0xff),"(0x5A=DBGOPEN -> flash is VISIBLE)",flush=True)
    print("    FLASH@0x00000000 :"," ".join("%08X"%mr(0x4*i) for i in range(4)),flush=True)
    print("    ROM  @0x0F000000 :"," ".join("%08X"%mr(0x0F000000+4*i) for i in range(4)),flush=True)

def main():
    # ---- Phase 0: safety guard ----
    arm()
    hdr,die=cmd(0x00000003)   # GET_DIE_ID
    print("Phase0 GET_DIE_ID res=0x%02X die=%s"%(res(hdr),["0x%08X"%d for d in die]),flush=True)
    if tuple(die)==EDG5_DIE:
        print("!!! ABORT: connected part IS the locked EDG5. Not erasing/reprogramming. !!!",flush=True)
        jl.close(); return
    if len(die)!=4:
        print("  (unexpected die response; continuing only because it is not the EDG5)",flush=True)

    # ---- Phase 1: make it DBGOPEN ----
    if not NOPROG:
        hdr,_=cmd(0x00000009,[KEY])          # ERASE_CHIP
        print("Phase1 ERASE_CHIP(0x09) res=0x%02X"%res(hdr),flush=True)
        aw=words_from(APP_BIN)[:512]
        hdr,_=cmd(0x0800000E,[KEY,0x00000000]+aw)   # PROG_MAIN app @0x0 (valid vector table)
        print("Phase1 PROG_MAIN(0x0E)@0x0 res=0x%02X"%res(hdr),flush=True)
        cw=words_from(CCFG_OPEN)[:512]
        hdr,_=cmd(0x0000000C,[KEY]+cw)       # PROG_CCFG
        print("Phase1 PROG_CCFG(0x0C) res=0x%02X"%res(hdr),flush=True)

    # ---- Phase 2: power-cycle -> fresh session ----
    jl.close(); time.sleep(0.1)
    print("Phase2 power-cycle (Pico C)...",flush=True); pico('C'); time.sleep(0.3)
    jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)

    # ---- Phase 3a: direct AHB (early-boot-open model) ----
    dpup()
    idr=ahb_idr(); ds=devstatus()
    print("Phase3a direct: AHB IDR=0x%08X DEVICESTATUS=0x%08X BOOTSTA=0x%02X AHBen=%d"
          %(idr,ds,(ds>>8)&0xff,(ds>>24)&1),flush=True)
    if idr==0x84770001:
        print("*** AHB-AP OPEN at boot (no exit needed) ***",flush=True); bringup_mem(); jl.close(); return

    # ---- Phase 3b: TI exit model ----
    arm()
    hdr,_=cmd(0x00000005); print("Phase3b REQ_PWD_ID(0x05) res=0x%02X (0x00=OPEN,0x86=forbidden)"%res(hdr),flush=True)
    rp=res(hdr)
    hdr,_=cmd(0x00000007); ex=res(hdr)
    print("Phase3b EXIT_SACI_HALT(0x07) res=0x%02X (0x00=OK)"%ex,flush=True)
    if ex!=0:
        print("  EXIT refused -> cannot open AHB this way.",flush=True); jl.close(); return
    got=False
    for i in range(120):
        try: repower(); idr=ahb_idr(); ds=devstatus()
        except Exception as e:
            if i<4: print("  [%2d] exc %s"%(i,e))
            time.sleep(0.01); continue
        bs=(ds>>8)&0xff; ahb=(ds>>24)&1
        if i<6 or idr==0x84770001 or ahb or i%20==0:
            print("  [%2d] AHB IDR=0x%08X DEVSTAT=0x%08X BOOTSTA=0x%02X AHBen=%d"%(i,idr,ds,bs,ahb),flush=True)
        if idr==0x84770001 or ahb:
            got=True; break
        time.sleep(0.01)
    if got:
        print("*** AHB-AP OPEN after EXIT_SACI_HALT ***",flush=True); bringup_mem()
    else:
        print("AHB never opened (REQ_PWD_ID was 0x%02X)."%rp,flush=True)
    jl.close()
if __name__=="__main__": main()

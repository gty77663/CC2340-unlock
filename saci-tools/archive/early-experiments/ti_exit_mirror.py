#!/usr/bin/env python3
# ti_exit_mirror.py - Mirror TI libFlashCC23xx.so FlashDeviceLoki::ExitSaci EXACTLY and
# then bring up AHB, to find out why our previous repower()-based poll read a frozen
# DEVICESTATUS (0x020D2005) forever.
#
# TI's ExitSaci (decompiled):
#   ReadDeviceInfo(); SetCoreById("CS_DAP_0"); if !IsConnected(): Connect(false)
#   lc = CFGAP_DEVICESTATUS & 0xFF   (gate 3/4/5 = TESTFT/ENGRDEV/PRODDEV)
#   r = ExitSaciHalt(0x07)
#       r==0x86 -> ReportError("Halting at entry not allowed") + ExitSaciRun(0x15)
#       r!=0    -> throw
#   poll (live CS_DAP_0, NO re-reset-to-SACI) until target leaves boot code, else timeout.
#
# The decisive variable vs open_ahb.py: we poll with a FULL fresh DAP reconnect
# (coresight_configure tif_init=True = TI's "SetCoreById CS_DAP_0 / Connect") each tick,
# instead of the stale DP_ABORT+CTRLSTAT poke. If BOOTSTA now actually MOVES off 0x20 we
# win; if it stays 0x20 even with a clean reconnect, IceMelter truly re-parks every SWD
# attach and that is the real trap.
#
# Assumes the bench part is ALREADY provisioned (DBGOPEN ccfg + valid app) from the last
# open_ahb.py run. Use --prog to re-provision. plain python3 (NOT -I).
import sys, time, struct, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
CFG_AP=0x01000000; AHB_B0=0x00000000; AHB_BF=0x000000F0
TXD,TXCTL,RXD,RXCTL=0,1,2,3
KEY=0xB7E3A08F; CSW=0x23000002
EDG5_DIE=(0x5A04C0E0,0x498C5A00,0x00000000,0x400070EC)
CCFG_OPEN="../charapp/ccfg_open.bin"; APP_BIN="../charapp/charapp_busy.bin"
PROG="--prog" in sys.argv
RUNMODE="--run" in sys.argv      # force ExitSaciRun (0x15) instead of Halt (0x07)

jl=pylink.JLink(); jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)

def dpup():                       # == TI SetCoreById("CS_DAP_0") + Connect : full clean DAP attach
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
def mr(a): sel(AHB_B0); apw(1,a); apr(3); return apr(3)&0xFFFFFFFF
def pico(c):
    import serial
    s=serial.Serial('/dev/ttyACM0',115200,timeout=0.1); time.sleep(0.05)
    s.reset_input_buffer(); s.write(c.encode()); s.flush(); time.sleep(0.4); s.close()

def bootname(bs):
    return {0x20:"SACI",0x38:"TOOLS_HALT",0x80:"BLDR",0x81:"BLDR_WAIT",
            0xC0:"APP_ENTRY",0xC1:"APP_WAIT"}.get(bs, "boot<=0x1F" if bs<=0x1F else "?")

def bringup_mem():
    sel(AHB_B0); apw(0,CSW)
    print("    CCFG @0x4E020000 :"," ".join("%08X"%mr(0x4E020000+4*i) for i in range(4)),flush=True)
    print("    CCFG auth@0x4E0207D0:", "0x%02X"%(mr(0x4E0207D0)&0xff),"(0x5A=DBGOPEN)",flush=True)
    print("    FLASH@0x00000000 :"," ".join("%08X"%mr(0x4*i) for i in range(4)),flush=True)
    print("    ROM  @0x0F000000 :"," ".join("%08X"%mr(0x0F000000+4*i) for i in range(4)),flush=True)

def main():
    # guard + optional reprovision
    arm()
    hdr,die=cmd(0x00000003)
    print("GUARD GET_DIE_ID res=0x%02X die=%s"%(res(hdr),["0x%08X"%d for d in die]),flush=True)
    if tuple(die)==EDG5_DIE:
        print("!!! ABORT: connected part IS the locked EDG5. !!!",flush=True); jl.close(); return
    if PROG:
        hdr,_=cmd(0x00000009,[KEY]); print("PROG ERASE_CHIP res=0x%02X"%res(hdr),flush=True)
        aw=words_from(APP_BIN)[:512]
        hdr,_=cmd(0x0800000E,[KEY,0x00000000]+aw); print("PROG PROG_MAIN res=0x%02X"%res(hdr),flush=True)
        cw=words_from(CCFG_OPEN)[:512]
        hdr,_=cmd(0x0000000C,[KEY]+cw); print("PROG PROG_CCFG res=0x%02X"%res(hdr),flush=True)
        jl.close(); time.sleep(0.1)
        print("power-cycle after prog...",flush=True); pico('C'); time.sleep(0.3)
        jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)

    # ---- mirror ExitSaci ----
    # (a) clean DAP attach + enter SACI for the exit handshake
    arm()
    # (b) ReadDeviceInfo / ReqPasswordId = confirm authorized
    hdr,_=cmd(0x00000005); rp=res(hdr)
    print("ReqPasswordId(0x05) res=0x%02X (0x00=OPEN,0x86=forbidden)"%rp,flush=True)
    # (c) lifecycle gate (same word TI reads)
    ds=devstatus(); lc=ds&0xFF
    print("lifecycle = CFGAP_DEVICESTATUS&0xFF = 0x%02X (DEVSTAT=0x%08X) %s"
          %(lc,ds,"ALLOWED(3/4/5)" if lc in (3,4,5) else "NOT in {3,4,5}"),flush=True)
    sel(SEC_MB)  # back to mailbox for the exit command
    # (d) ExitSaciHalt(0x07), with TI's 0x86 -> ExitSaciRun(0x15) fallback
    if RUNMODE:
        hdr,_=cmd(0x00000015); ex=res(hdr); print("ExitSaciRun(0x15) res=0x%02X"%ex,flush=True)
    else:
        hdr,_=cmd(0x00000007); ex=res(hdr); print("ExitSaciHalt(0x07) res=0x%02X"%ex,flush=True)
        if ex==0x86:
            print("  -> 0x86: 'Halting at entry not allowed' ; TI fallback ExitSaciRun(0x15)",flush=True)
            hdr,_=cmd(0x00000015); ex=res(hdr); print("  ExitSaciRun(0x15) res=0x%02X"%ex,flush=True)
    if ex not in (0x00,):
        print("  exit refused (0x%02X) -> stop"%ex,flush=True); jl.close(); return

    # ---- (e) TI poll loop: LIVE CS_DAP_0 re-read, FRESH tif_init attach each tick ----
    print("--- poll: fresh DAP attach each tick (mirrors SetCoreById/Connect re-read) ---",flush=True)
    got=False; prev=None
    for i in range(40):
        try:
            dpup()                      # TI "Connect" = full clean attach, NOT stale poke
            ds=devstatus(); idr=ahb_idr()
        except Exception as e:
            print("  [%2d] attach/read exc: %s"%(i,e),flush=True); time.sleep(0.05); continue
        bs=(ds>>8)&0xff; ahb=(ds>>24)&1
        tag="" if ds!=prev else "  (unchanged)"
        print("  [%2d] DEVSTAT=0x%08X BOOTSTA=0x%02X(%s) AHBen=%d AHB_IDR=0x%08X%s"
              %(i,ds,bs,bootname(bs),ahb,idr,tag),flush=True)
        prev=ds
        if idr==0x84770001 or ahb: got=True; break
        # left boot code? (not in saci/boot/bootloader)
        if bs not in (0x20,0x80,0x81) and bs>0x1F and bs not in (0x38,):
            # reached app/halt without AHB -> check IDR once more then stop loop
            pass
        time.sleep(0.05)
    if got:
        print("*** AHB-AP OPEN ***",flush=True); bringup_mem()
    else:
        print("AHB never opened; BOOTSTA trajectory above shows whether device left SACI.",flush=True)
    jl.close()

if __name__=="__main__": main()

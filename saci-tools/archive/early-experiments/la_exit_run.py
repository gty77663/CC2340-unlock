#!/usr/bin/env python3
# la_exit_run.py - drive SACI arm -> REQ_PWD_ID -> EXIT_SACI_HALT -> re-power probe,
# slowly (J-Link @ given kHz) so a parallel logic-analyzer capture can decode the SWD.
# Prints a host-side timeline. Intended to run INSIDE a sigrok capture window.
import sys, time, serial, pylink
SPEED=int(sys.argv[1]) if len(sys.argv)>1 else 1000   # kHz
LEAD =float(sys.argv[2]) if len(sys.argv)>2 else 1.5   # s before first SWD, lets capture arm
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
CFG_AP=0x01000000; AHB_B0=0x00000000; AHB_BF=0x000000F0
TXD,TXCTL,RXD,RXCTL=0,1,2,3
def ts(): return "%7.3f"%(time.time()-T0)
def log(*a): print(ts(),*a,flush=True)
jl=pylink.JLink(); jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(SPEED)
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
def wait_tx(dl=0.5):
    t=time.time()+dl
    while time.time()<t:
        if not(apr(TXCTL)&1): return True
    return False
def send(w,first):
    wait_tx(); apw(TXCTL,0x02 if first else 0x00); apw(TXD,w)
def recv_full(dl=0.8):
    t=time.time()+dl
    while time.time()<t:
        if apr(RXCTL)&1: break
    else:
        log("  recv_full: TIMEOUT waiting for RXD"); return None,[]
    hdr=apr(RXD); dwc=(hdr>>24)&0xff; data=[]
    for _ in range(dwc):
        t=time.time()+dl
        while time.time()<t:
            if apr(RXCTL)&1: break
        data.append(apr(RXD))
    return hdr,data
def cmd(first_word, params=()):
    send(first_word,True)
    for p in params: send(p,False)
    wait_tx()
    return recv_full()
def ahb_idr(): sel(AHB_BF); v=apr(3); sel(AHB_B0); return v
def cfg_ds():  sel(CFG_AP); apr(3); return apr(3)
T0=time.time()
pico=serial.Serial("/dev/ttyACM0",115200,timeout=0.1); time.sleep(0.05)
log("POR (pico C)"); pico.reset_input_buffer(); pico.write(b"C"); pico.flush()
time.sleep(LEAD)
log("arm SACI"); arm()
h,_=cmd(0x00000005); log("REQ_PWD_ID     res=0x%02X"%(((h or 0)>>16)&0xff))
log(">>> EXIT_SACI_HALT now")
h,_=cmd(0x00000007);  log("EXIT_SACI_HALT res=0x%02X"%(((h or 0)>>16)&0xff))
# immediate raw read (no resync)
try: cs=jl.coresight_read(DP_CTRLSTAT,ap=False)
except Exception as e: cs=-1
log("raw CTRL/STAT=0x%08X  AHB IDR=0x%08X"%(cs&0xFFFFFFFF,ahb_idr()))
# re-power attempts
for i in range(20):
    try:
        jl.coresight_write(DP_ABORT,0x1E,ap=False)
        jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
        cs=jl.coresight_read(DP_CTRLSTAT,ap=False); idr=ahb_idr(); ds=cfg_ds()
    except Exception as e:
        print("%s [%2d] exc %s"%(ts(),i,e)); time.sleep(0.02); continue
    if i<3 or idr==0x84770001:
        log("[%2d] CTRL/STAT=0x%08X AHB IDR=0x%08X DEVSTAT=0x%08X BOOTSTA=0x%02X"%(i,cs,idr,ds,(ds>>8)&0xff))
    if idr==0x84770001: log("*** AHB OPEN ***"); break
    time.sleep(0.02)
log("done"); pico.write(b"M"); pico.flush(); time.sleep(0.1)
log("DIO24: %r"%(pico.read(32).decode(errors='replace').strip()))
pico.close(); jl.close()

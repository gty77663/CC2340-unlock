#!/usr/bin/env python3
# exit_fast_ahb.py - catch AHB-AP in the window after EXIT_SACI_HALT, BEFORE the
# watchdog resets the spin-only stub app. Key difference vs earlier scripts: send
# EXIT_SACI_HALT as TX-only (do NOT call recv_full, which burns ~0.8s waiting for a
# response that never comes), then immediately tight-poll AHB-AP IDR on the same link.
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
def main():
    arm()
    h,_=cmd(0x00000005); print("REQ_PWD_ID res=0x%02X (0x00=OPEN)"%(((h or 0)>>16)&0xff),flush=True)
    # send EXIT_SACI_HALT TX-only; do NOT wait for a response
    send(0x00000007,True)
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    print("EXIT sent (no recv). Hammering AHB IDR...",flush=True)
    t0=time.time(); best=0; seen=set(); first_open=None
    n=0
    while time.time()-t0<1.2:
        try: idr=ahb_idr()
        except Exception as e:
            print("  %.3f ahb read exc: %s"%(time.time()-t0,e),flush=True);
            try: jl.coresight_write(DP_ABORT,0x1E,ap=False); jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
            except Exception: pass
            continue
        n+=1
        if idr not in seen:
            seen.add(idr)
            try: ds=cfg_ds()
            except Exception: ds=0
            print("  %.3f  AHB IDR=0x%08X  DEVSTAT=0x%08X BOOTSTA=0x%02X AHBen=%d (new value)"%(time.time()-t0,idr,ds,(ds>>8)&0xff,(ds>>24)&1),flush=True)
        if idr==0x84770001 and first_open is None:
            first_open=time.time()-t0; print("  *** AHB-AP OPEN at %.3fs ***"%first_open,flush=True); break
    print("polls=%d distinct IDR values=%s"%(n,["0x%08X"%v for v in sorted(seen)]),flush=True)
    jl.close()
if __name__=="__main__": main()

#!/usr/bin/env python3
# bootwindow_catch.py - catch the ROM debug-probe wait loop at boot.
# Theory (from capture: part was at BOOTSTA=0x81, AHB on, at capture start): the ROM
# enters *_WAITLOOP_DBGPROBE and enables AHB-AP only when a debug probe is present
# during the boot window. So: power-cycle the target (Pico C) while actively driving
# SWD, and poll CFGAP.DEVICESTATUS until BOOTSTA=0x81/0xC1/0x38 and AHB bit24=1.
import time, struct, serial, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
CFG_AP=0x01000000; AHB_BF=0x000000F0; AHB_B0=0x00000000
jl=pylink.JLink(); jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)
def dpup():
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT,0x1E,ap=False)
    jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
def sel(s): jl.coresight_write(DP_SELECT,s,ap=False)
def apr(r): return jl.coresight_read(r,ap=True)
def devstatus():
    sel(CFG_AP); apr(0); did=apr(0); apr(3); ds=apr(3); return did,ds
def ahb_idr():
    sel(AHB_BF); apr(3); idr=apr(3); sel(AHB_B0); return idr
# power-cycle with SWD active
pico=serial.Serial("/dev/ttyACM0",115200,timeout=0.1); time.sleep(0.05)
dpup()                       # DP powered/ready before POR
pico.reset_input_buffer(); pico.write(b"C"); pico.flush()
t0=time.time(); best=None; hit=None
while time.time()-t0<2.0:
    try:
        dpup(); did,ds=devstatus()
    except Exception:
        continue
    bs=(ds>>8)&0xff; ahb=(ds>>24)&1
    if ds and ds!=0: best=(did,ds)
    if bs in (0x81,0xC1,0x38) or ahb:
        hit=(did,ds,bs,ahb); break
pico.close()
if hit:
    did,ds,bs,ahb=hit
    print("CAUGHT wait loop: DEVICESTATUS=0x%08X BOOTSTA=0x%02X AHB_en=%d (t=%.2fs)"%(ds,bs,ahb,time.time()-t0))
    idr=ahb_idr(); print("AHB-AP IDR=0x%08X  %s"%(idr,"OPEN!" if idr==0x84770001 else "closed"))
else:
    did,ds=best if best else (0,0)
    print("no wait loop caught in 2s. last DEVICESTATUS=0x%08X BOOTSTA=0x%02X AHB_en=%d"%(ds,(ds>>8)&0xff,(ds>>24)&1))
    idr=ahb_idr(); print("AHB-AP IDR=0x%08X"%idr)
jl.close()

#!/usr/bin/env python3
# Test: arm SACI (RSTCTL=0x5C) then EXIT_SACI_HALT(0x07) over raw CoreSight,
# then read AHB-AP IDR. If IDR=0x84770001 => 0x07 opens AHB-AP (the flasher foundation).
import time, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000; AHB=0x00000000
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
dpup()
sel(SEC_RST)
try: apw(2,0x5C)
except Exception: pass
time.sleep(0.05); dpup()
sel(SEC_MB)
for _ in range(16):
    if apr(RXCTL)&1: apr(RXD)
    else: break
def send(w,first):
    for _ in range(5000):
        if not(apr(TXCTL)&1): break
    apw(TXCTL,0x02 if first else 0x00); apw(TXD,w)
def recv():
    for _ in range(200000):
        if apr(RXCTL)&1: break
    return apr(RXD)
# NOP
send(0x01,True); r=recv(); print("NOP(0x01)   resp=0x%08X res=0x%02X"%(r,(r>>16)&0xff))
# REQ_PWD_ID
send(0x05,True); r=recv(); print("REQ_PWD(0x05) resp=0x%08X res=0x%02X dwc=%u"%(r,(r>>16)&0xff,(r>>24)&0xff))
# EXIT_SACI_HALT
send(0x07,True); r=recv(); print("EXIT_HALT(0x07) resp=0x%08X res=0x%02X"%(r,(r>>16)&0xff))
time.sleep(0.05)
# read AHB-AP IDR
sel(0x000000F0)   # AHB-AP bank 0xF (IDR)
idr=apr(3)
sel(AHB)
apw(0,0x23000002); apw(1,0x00000000); f0=apr(3)
apw(1,0x4E020008); pav=apr(3)
print("AHB IDR=0x%08X  flash[0]=0x%08X  CCFG.pAppVtor=0x%08X"%(idr,f0,pav))
print(">>> AHB-AP OPEN" if idr==0x84770001 else ">>> AHB-AP still firewalled (0x%08X)"%idr)
jl.close()

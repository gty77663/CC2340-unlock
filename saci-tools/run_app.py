#!/usr/bin/env python3
# Arm SACI and EXIT_SACI_RUN (0x15) to launch the app at CCFG.pAppVtor under the probe.
import time, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
TXD,TXCTL,RXD,RXCTL=0,1,2,3
jl=pylink.JLink(); jl.open(); jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)
def dpup():
    jl.coresight_configure(perform_tif_init=True)
    jl.coresight_write(DP_ABORT,0x1E,ap=False); jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
    for _ in range(200):
        if (jl.coresight_read(DP_CTRLSTAT,ap=False)&0xA0000000)==0xA0000000: break
def apw(r,v): jl.coresight_write(r,v,ap=True)
def apr(r):   return jl.coresight_read(r,ap=True)
def sel(s):   jl.coresight_write(DP_SELECT,s,ap=False)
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
def recv():
    for _ in range(200000):
        if apr(RXCTL)&1: break
    return apr(RXD)
send(0x15,True)
for _ in range(20000):
    if not(apr(TXCTL)&1): break
r=recv()
print("EXIT_SACI_RUN(0x15) resp=0x%08X res=0x%02X"%(r,(r>>16)&0xff))
jl.close()

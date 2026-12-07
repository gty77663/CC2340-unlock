#!/usr/bin/env python3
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
def send(w,first):
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    apw(TXCTL,0x02 if first else 0x00); apw(TXD,w)
def recv():
    for _ in range(100000):
        if apr(RXCTL)&1: break
    return apr(RXD)
dpup(); sel(SEC_RST)
try: apw(2,0x5C)
except: pass
time.sleep(0.05); dpup(); sel(SEC_MB)
for _ in range(16):
    if apr(RXCTL)&1: apr(RXD)
    else: break
send(0x01,True); recv()
send(0x05,True); r=recv(); print("REQ_PWD res=0x%02X"%((r>>16)&0xff))
send(0x15,True)
jl.close()
import sys; sys.exit(0)
for _ in range(20000):
    if not(apr(TXCTL)&1): break
# short poll for ack (may not respond if SACI exits)
for _ in range(3000):
    if apr(RXCTL)&1: break
try: print("EXIT_SACI_RUN resp=0x%08X"%apr(RXD))
except: print("EXIT_SACI_RUN (no resp = SACI exited, app running)")
jl.close()

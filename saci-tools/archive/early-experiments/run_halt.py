#!/usr/bin/env python3
import time, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000; AHB=0x00000000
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
send(0x01,True); print("NOP res=0x%02X"%((recv()>>16)&0xff))
send(0x05,True); r=recv(); print("REQ_PWD res=0x%02X dwc=%u"%((r>>16)&0xff,(r>>24)&0xff))
send(0x07,True); r=recv(); print("EXIT_SACI_HALT res=0x%02X"%((r>>16)&0xff))
time.sleep(0.1)
def mrd(addr):
    sel(AHB); apw(0,0x23000002); apw(1,addr); return apr(3)
def mwr(addr,val):
    sel(AHB); apw(0,0x23000002); apw(1,addr); apw(3,val)
sel(0x000000F0); print("AHB IDR = 0x%08X"%apr(3))
try:
    print("CLKENSET0=0x%08X IOC24=0x%08X DOE=0x%08X"%(mrd(0x40020014),mrd(0x40003160),mrd(0x40023500)))
    print("DHCSR=0x%08X (S_HALT bit17)"%mrd(0xE000EDF0))
    # release core to run the app
    mwr(0xE000EDF0, 0xA05F0001)   # DBGKEY|C_DEBUGEN (no halt)
    time.sleep(0.2)
    for i in range(6):
        d=mrd(0x40023200); print("DOUT=0x%08X bit24=%d"%(d,(d>>24)&1)); time.sleep(0.03)
except Exception as e:
    print("read err:",e)
jl.close()

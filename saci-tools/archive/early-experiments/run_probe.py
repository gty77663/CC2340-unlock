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
dpup(); sel(SEC_RST)
try: apw(2,0x5C)
except: pass
time.sleep(0.05); dpup(); sel(SEC_MB)
for _ in range(16):
    if apr(RXCTL)&1: apr(RXD)
    else: break
def send(w,first):
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    apw(TXCTL,0x02 if first else 0x00); apw(TXD,w)
send(0x15,True)                 # EXIT_SACI_RUN, don't wait for a response
time.sleep(0.2)
# read AHB (app running, auth open => AHB should be accessible, non-halting)
def rd(addr):
    sel(AHB); apw(0,0x23000002); apw(1,addr); return apr(3)
try:
    sel(0x000000F0); idr=apr(3)
    print("AHB IDR = 0x%08X"%idr)
    print("CLKENSET0  0x40020014 = 0x%08X (bit0 GPIO clk)"%rd(0x40020014))
    print("IOC24      0x40003160 = 0x%08X"%rd(0x40003160))
    print("GPIO DOE   0x40023500 = 0x%08X (bit24 out-en)"%rd(0x40023500))
    for i in range(5):
        print("GPIO DOUT  0x40023200 = 0x%08X (bit24=%d)"%(rd(0x40023200),(rd(0x40023200)>>24)&1))
    print("flash[0]=0x%08X flash[4]=0x%08X"%(rd(0x0),rd(0x4)))
    print("SRAM 0x20001000=0x%08X 0x2000100C=0x%08X"%(rd(0x20001000),rd(0x2000100C)))
except Exception as e:
    print("read err:",e)
jl.close()

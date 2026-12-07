#!/usr/bin/env python3
# get_fcfg_saci.py - read the ONLY FCFG words SACI will relay pre-glitch:
#   GET_DIE_ID (0x03) -> FCFG 0x4E000068 (deviceInfo.dieId, 4 words)
#   GET_TEST_ID(0x02) -> FCFG 0x4E0003E4 (testId, 4 words)  [0x24 past the perm word 0x4E0003C0]
# Confirms FCFG is live/readable by the ROM (vs the tools-client isolation zeros), and shows
# the bytes nearest the permission source. There is NO SACI command that reads 0x4E0003C0.
import time, struct, pylink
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
def cmd(first):
    send(first,True)
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    return recv_full()
def res(h): return (h>>16)&0xff
def main():
    arm()
    for cid,name,addr in [(0x03,"GET_DIE_ID ","0x4E000068"),(0x02,"GET_TEST_ID","0x4E0003E4")]:
        hdr,data=cmd(cid)
        print("%s(0x%02X) res=0x%02X  FCFG@%s = %s"
              %(name,cid,res(hdr),addr,["0x%08X"%d for d in data]),flush=True)
    print("(permission word 0x4E0003C0 has NO SACI relay command; only 0x02/0x03 above)",flush=True)
    jl.close()
if __name__=="__main__": main()

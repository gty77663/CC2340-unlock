#!/usr/bin/env python3
# fcfg_read.py - read the FCFG permission source word (0x4E0003C0, 4 words) from the chip
# via tools-client AHB, and replicate ROM FUN_0f002dd6 to compute the capability level that
# gates CheckPermission(0x20)/(0x1c). Proves whether the factory FCFG grants debug AHB.
#   permword source = FCFG[0x4E0003C0..+0xC], key=0x41008002, level table @ROM 0f002ec4.
#   Permission_IntegrityCheck = popcount.
import time, struct, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
AHB_B0=0x00000000; AHB_BF=0x000000F0
TXD,TXCTL,RXD,RXCTL=0,1,2,3
CSW=0x23000002
KEY=0x41008002
TABLE=[0x04,0x08,0x01,0x10,0x01,0x01,0x01,0x20,0x01,0x01,0x01,0x01,0x01,0x01,0x01,0x20]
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
def recv(dl=0.8):
    t=time.time()+dl
    while time.time()<t:
        if apr(RXCTL)&1: break
    else: return None
    return apr(RXD)
def cmd(fw):
    send(fw,True)
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    return recv()
def mr(a):
    apw(1,a)
    try: apr(3); return apr(3)&0xFFFFFFFF
    except Exception as e: return None
def popcount(x): return bin(x & 0xFFFFFFFF).count("1")

def decode_level(words):
    # mirror FUN_0f002dd6 loops over i in [0xC,8,4,0] (words[3],[2],[1],[0])
    order=[3,2,1,0]
    # loop1: high-byte popcount; if any >=2 -> level 1
    for idx in order:
        if popcount(((words[idx]^KEY)>>0x18)&0xFF) >= 2:
            return 0x01,"loop1 bail (high-byte popcount>=2)",None
    # loop3: build index from full-word popcount>=2
    uVar6=0; last=None
    for idx in order:
        last=popcount(words[idx]^KEY)
        uVar6=(uVar6*2)+(1 if last>=2 else 0)
    lvl=TABLE[last & 0xF] if last is not None else 0x01
    return lvl, "index(last_popcount)=%d uVar6=0x%X"%(last,uVar6), uVar6

def main():
    arm(); h=cmd(0x00000017)
    print("TOOLS_CLIENT(0x17) res=0x%02X"%(((h or 0)>>16)&0xff),flush=True)
    idr=0
    for _ in range(40):
        jl.coresight_write(DP_ABORT,0x1E,ap=False); jl.coresight_write(DP_CTRLSTAT,0x50000000,ap=False)
        sel(AHB_BF); idr=apr(3); sel(AHB_B0)
        if idr==0x84770001: break
        time.sleep(0.02)
    print("AHB IDR=0x%08X"%idr,flush=True)
    if idr!=0x84770001: jl.close(); return
    sel(AHB_B0); apw(0,CSW)
    print("--- calibration (known contents) ---",flush=True)
    print("  ROM  @0x0F000000 = 0x%08X (expect 0x20000400)"%(mr(0x0F000000) or 0),flush=True)
    print("  CCFG @0x4E020000 = 0x%08X (our ccfg_open pBldrVtor=0xFFFFFFFF)"%(mr(0x4E020000) or 0),flush=True)
    print("  CCFG @0x4E0207D0 = 0x%08X (auth byte, expect low=0x5A)"%(mr(0x4E0207D0) or 0),flush=True)
    print("  FCFG @0x4E000000 = 0x%08X"%(mr(0x4E000000) or 0),flush=True)
    base=0x4E0003C0
    words=[mr(base+4*i) for i in range(4)]
    print("FCFG permsrc @0x%08X:"%base,flush=True)
    for i,w in enumerate(words):
        print("  [%d] 0x%08X  ^key=0x%08X popcount(full)=%d popcount(hi)=%d"
              %(i,(w or 0),((w or 0)^KEY),popcount((w or 0)^KEY),popcount((((w or 0)^KEY)>>24)&0xFF)),flush=True)
    if all(w is not None for w in words):
        lvl,how,uv=decode_level(words)
        print("--- replicated FUN_0f002dd6 ---",flush=True)
        print("  computed capability level = 0x%02X   (%s)"%(lvl,how),flush=True)
        print("  CheckPermission(0x1c) [SITE1 early AHB] -> %s"%("PASS" if (0x1c&lvl) else "fail"),flush=True)
        print("  CheckPermission(0x20) [app-debug AHB]   -> %s"%("PASS" if (0x20&lvl) else "fail"),flush=True)
        print("  CheckPermission(0x30) [tools/flashprot] -> %s"%("PASS" if (0x30&lvl) else "fail"),flush=True)
    # extra: FCFG fields referenced by boot
    for a,n in [(0x4E000030,"FCFG+0x30"),(0x4E000034,"FCFG+0x34"),(0x4E000048,"FCFG+0x48(allowDbgPort nibble[31:28])")]:
        print("  %s @0x%08X = 0x%08X"%(n,a,(mr(a) or 0)),flush=True)
    jl.close()
if __name__=="__main__": main()

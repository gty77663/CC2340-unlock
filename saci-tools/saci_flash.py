#!/usr/bin/env python3
# Raw-CoreSight CC2340 SACI flasher. No JLINKARM_Connect, no AHB flashloader.
# Reverse-engineered from swd-capture-50khz.sr (ccfg_tool.py's actual mechanism):
#   0x0C = program CCFG  : TX = [0x0C, key, <512 CCFG words>]   (CCFG @0x4E020000 implied)
#   0x0E = program app   : TX = [0x0800000E, key, addr, <512 data words>]
#   0x07 = EXIT_SACI_HALT
# See debug-ap-gating-findings.md. Usage: saci_flash.py ccfg <file> | app <file> <addr>
import sys, time, struct, zlib, pylink
DP_ABORT,DP_CTRLSTAT,DP_SELECT=0,1,2
SEC_RST=0x02000010; SEC_MB=0x02000000
TXD,TXCTL,RXD,RXCTL=0,1,2,3
KEY=0xB7E3A08F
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
def recv(budget=400000):
    for _ in range(budget):
        if apr(RXCTL)&1: break
    return apr(RXD)
def words_from(path):
    b=open(path,'rb').read()
    b=b+b'\xff'*((-len(b))%4)
    return [struct.unpack_from('<I',b,i)[0] for i in range(0,len(b),4)]
def cmd_frame(first_word, params):
    send(first_word,True)
    for p in params: send(p,False)
    # drain TX
    for _ in range(20000):
        if not(apr(TXCTL)&1): break
    return recv()
# (data_start, data_len, crc_offset) for the four CCFG parts — matches ROM
# CCFG_ValidateCrcSections@0f000fb8 (len/offset consts @0f001244=0x73C,0x74C,0x7FC)
CCFG_CRC_PARTS=[(0x000,0x00C,0x00C),(0x010,0x73C,0x74C),(0x750,0x07C,0x7CC),(0x7D0,0x02C,0x7FC)]
def ccfg_crcs(path):
    b=open(path,'rb').read()
    b=(b+b'\xff'*(0x800-len(b)))[:0x800]
    return [zlib.crc32(b[ds:ds+dl])&0xFFFFFFFF for ds,dl,co in CCFG_CRC_PARTS]
def verify_ccfg(ccfgfile):
    # 0x11 VERIFY_CCFG, checkExpCrcs=1 (bit16), skipUserRec=0: checks flashed CCFG
    # against BOTH its embedded CRCs AND our expected CRCs. result 0x00 => SUCCESS.
    bc,ce,ur,dc = ccfg_crcs(ccfgfile)
    r=cmd_frame(0x00010011, [bc,ce,ur,dc])
    res=(r>>16)&0xff
    print("VERIFY_CCFG(0x11) exp[boot=0x%08X central=0x%08X userRec=0x%08X debug=0x%08X]"%(bc,ce,ur,dc))
    print("  resp=0x%08X result=0x%02X  %s"%(r,res,"SUCCESS - flash CCFG matches file" if res==0 else "MISMATCH/NOT_ALLOWED"))
    return res==0
def app_region(path):
    b=open(path,'rb').read()
    b=b+b'\x00'*((-len(b))%2048 if len(b)%2048 else 0)
    if len(b)<2048: b=b+b'\x00'*(2048-len(b))
    b=b[:2048]
    words=[struct.unpack_from('<I',b,i)[0] for i in range(0,2048,4)]
    return words, zlib.crc32(b)&0xFFFFFFFF
def main():
    what=sys.argv[1]
    arm()
    if what=="prov":
        # full capture sequence: 0x0E app -> 0x10 verify -> 0x0C ccfg -> 0x11 commit -> 0x07
        appfile, addr, ccfgfile = sys.argv[2], int(sys.argv[3],0), sys.argv[4]
        aw, acrc = app_region(appfile)
        r=cmd_frame(0x0800000E, [KEY, addr]+aw)
        print("0x0E app  @0x%08X res=0x%02X"%(addr,(r>>16)&0xff))
        r=cmd_frame(0x00000010, [addr, 0x800, acrc])
        print("0x10 verify crc=0x%08X res=0x%02X"%(acrc,(r>>16)&0xff))
        cw=words_from(ccfgfile)[:512]; cw+= [0xFFFFFFFF]*(512-len(cw))
        r=cmd_frame(0x0000000C, [KEY]+cw)
        print("0x0C ccfg res=0x%02X"%((r>>16)&0xff))
        verify_ccfg(ccfgfile)
        r=cmd_frame(0x00000007, [])
        print("0x07 exit resp=0x%08X"%r); jl.close(); return
    if what=="verifyccfg":
        verify_ccfg(sys.argv[2]); jl.close(); return
    if what=="ccfg":
        data=words_from(sys.argv[2])[:512]
        data += [0xFFFFFFFF]*(512-len(data))
        r=cmd_frame(0x0000000C, [KEY]+data)
        print("PROGRAM CCFG (0x0C) resp=0x%08X res=0x%02X"%(r,(r>>16)&0xff))
    elif what=="app":
        addr=int(sys.argv[3],0)
        data=words_from(sys.argv[2])[:512]
        data += [0x00000000]*(512-len(data))
        r=cmd_frame(0x0800000E, [KEY, addr]+data)
        print("PROGRAM APP (0x0E) @0x%08X resp=0x%08X res=0x%02X"%(addr,r,(r>>16)&0xff))
    # exit saci halt
    r=cmd_frame(0x00000007, [])
    print("EXIT_SACI_HALT(0x07) resp=0x%08X"%r)
    jl.close()
if __name__=="__main__": main()

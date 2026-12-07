#!/usr/bin/env python3
# Raw-CoreSight CC2340 SACI chip-erase. NO JLINKARM_Connect/InitTarget (that path
# flakes with _SACI_WaitForRxDataReady timeouts). Sequence reverse-engineered from
# swd-capture-50khz.sr (user's working JLinkExe erase). See debug-ap-gating-findings.md.
import sys, time, pylink
DP_ABORT, DP_CTRLSTAT, DP_SELECT, DP_RDBUF = 0,1,2,3
SEC_RSTCTL_BANK = 0x02000010   # SEC-AP bank1 (RSTCTL @0x18 = AP reg2)
SEC_MBOX_BANK   = 0x02000000   # SEC-AP bank0 (TXD r0, TXCTL r1, RXD r2, RXCTL r3)
RSTCTL_ENTER_SACI = 0x0000005C
ERASE_CHIP_KEY    = 0xB7E3A08F
TXD,TXCTL,RXD,RXCTL = 0,1,2,3
def main():
    jl=pylink.JLink(); jl.open()
    jl.set_tif(pylink.enums.JLinkInterfaces.SWD); jl.set_speed(4000)
    def dp_up():
        jl.coresight_configure(perform_tif_init=True)
        jl.coresight_write(DP_ABORT, 0x1E, ap=False)      # clear sticky errors
        jl.coresight_write(DP_CTRLSTAT, 0x50000000, ap=False)  # CDBG/CSYS PWRUPREQ
        for _ in range(200):
            if (jl.coresight_read(DP_CTRLSTAT, ap=False) & 0xA0000000)==0xA0000000: break
    def apw(reg,val): jl.coresight_write(reg,val,ap=True)
    def apr(reg):     return jl.coresight_read(reg,ap=True)
    # 1) connect DP
    dp_up()
    # 2) arm SACI: SELECT bank1, write RSTCTL=0x5C (resets into SACI; link drops)
    jl.coresight_write(DP_SELECT, SEC_RSTCTL_BANK, ap=False)
    try: apw(2, RSTCTL_ENTER_SACI)
    except Exception as e: pass
    time.sleep(0.05)
    # 3) re-establish link after the reset, re-powerup
    dp_up()
    # 4) mailbox bank
    jl.coresight_write(DP_SELECT, SEC_MBOX_BANK, ap=False)
    # drain stale RXD
    for _ in range(16):
        if apr(RXCTL)&1: apr(RXD)
        else: break
    def send(word, first):
        for _ in range(5000):
            if not (apr(TXCTL)&1): break
        apw(TXCTL, 0x02 if first else 0x00)
        apw(TXD, word)
    def recv():
        for _ in range(200000):
            if apr(RXCTL)&1: break
        return apr(RXD)
    # 5) ERASE_CHIP: word0=0x09, word1=key
    send(0x00000009, True)
    send(ERASE_CHIP_KEY, False)
    # 6) wait out the (slow) full-chip erase, then read response word
    for _ in range(2000000):
        rc=apr(RXCTL)
        if rc & 1: break                       # RXD_FULL
        if (rc & 8) and not (rc & 4): break     # CMD_ERROR and not WORKING
    r=apr(RXD)
    res=(r>>16)&0xff
    print("ERASE response word0 = 0x%08X  result=0x%02X -> %s" % (
        r, res, "SUCCESS (CCFG invalidated + MAIN erased; POWER-CYCLE)" if res==0 else
                ("NOT_ALLOWED (allowChipErase forbidden)" if res==0x86 else "FAIL/other")))
    jl.close()
    return 0 if res==0 else 2
if __name__=="__main__": sys.exit(main())

# CC2340 SACI mailbox protocol — authoritative notes

Source: TI's own GEL scripts shipped with UniFlash, which are plaintext and
definitive (no reverse engineering needed for the protocol itself):
`~/ti/uniflash_9.7.1/.../ccs_base/emulation/gel/cc23xx_dap_saci_util.gel`
(+ `cc23xx_dap.gel`, `cc23xx_jlink.gel`). This supersedes the earlier
reverse-engineered reconstruction — and matches it.

## The SEC-AP mailbox registers  (CONFIRMED on hardware — see FINDINGS.md)
SEC-AP = **APSEL 2**, select bank 0 with DP `SELECT = 0x02000000`. The DSSM
mailbox is **four plain AP registers in bank 0** (no address-latch; an earlier
guess in this file about `0x50000000` indirection was wrong):

| AP reg | name  | role |
|:-----:|-------|------|
| 0 | TXD   | write command / parameter words |
| 1 | TXCTL | bit0 TXD_FULL, bit1 CMD_START |
| 2 | RXD   | read response words |
| 3 | RXCTL | bit0 RXD_FULL, bit2 CMD_WORKING, bit3 CMD_ERROR |

Arming: the mailbox only responds after the chip's "reset via SEC-AP" (performed
inside `JLINKARM_Connect()`); a plain pin reset enters SACI but does not arm it.
A working open client is `cc2340_saci.c`.

Flag bits:
- TXCTL: bit0 `TXD_FULL`, bit1 `CMD_START`
- RXCTL: bit0 `RXD_FULL`, bit1 `CMD_ABORTED`, bit2 `CMD_WORKING`, bit3 `CMD_ERROR`

## Entering SACI (the step a plain pin reset does NOT do)
`EnterSaci()` resets the device **via the `SECAP_RSTCTL` register in SEC-AP** and
disables the SACI inactivity timeout so the part stays in SACI. This is
implemented in TI's flash DLL / SEGGER's DLL, not in the GEL. **A plain nRESET
pin reset boots the locked part into SACI (BOOTSTA=0x20) but does not arm the
SEC-AP DSSM mailbox** — which is exactly why our standalone reads returned 0
while CFG-AP reads (DEVICEID/DEVICESTATUS) worked.

## REQ_PWD_ID (0x05) — exact sequence (TI `SaciReqPasswordId()`)
```
respSeq = nextSeq++;
SaciWaitForTxDataEmpty();                       // poll TXCTL until TXD_FULL==0
SaciWriteTxWord( (0<<16)|(respSeq<<8)|0x05, 1); // isFirstWord=1 -> set CMD_START, then write TXD
SaciWaitForTxDataEmpty();                        // wait until device consumed the word
SaciWaitForRxDataReady();                        // poll RXCTL until RXD_FULL==1
respHeader = SaciReadRxWord();                   // read RXD
result = (respHeader >> 16) & 0xFF;              // 0x00 = SUCCESS
if (result != 0) return result;                  // NOT_ALLOWED etc.
wc = (respHeader >> 24) & 0xFF;                  // dataWordCount: 2 if pwdId present
if (wc == 2) {
    SaciWaitForRxDataReady(); pwdIdWord0 = SaciReadRxWord();  // bytes 0..3
    SaciWaitForRxDataReady(); pwdIdWord1 = SaciReadRxWord();  // bytes 4..7
}
```
`SaciWriteTxWord(value,isFirst)`: write `CMD_START`(isFirst) or `0` to TXCTL,
then `value` to TXD. `SaciReadRxWord()`: read RXD (the read pops the FIFO /
clears RXD_FULL). 64-bit pwdId = `pwdIdWord1:pwdIdWord0`, first byte = word0[7:0]
(TRM Table 8-10). pwdId is a non-secret lookup label, not the password.

## Result codes (SCR_*)
0x00 SUCCESS · 0x80 INVALID_CMD_ID · 0x81 INVALID_ADDRESS · 0x82 INVALID_SIZE ·
0x83 INVALID_KEY · 0x84 FLASH_FSM · 0x85 PARAM_BUF_OVFL · 0x86 NOT_ALLOWED ·
0x87 CRC32_MISMATCH · 0x88 INVALID_PWD · 0x89 BLANK_CHECK · 0xFF CMD_FAILED

## Status of the standalone J-Link script
`CC2340_ReqPwdId.JLinkScript` implements this sequence correctly, but the SEC-AP
transport (how `SECAP_*` reads/writes map to J-Link AP accesses) plus the
`SECAP_RSTCTL` activation are provided by TI's/SEGGER's closed DLLs. Without the
`EnterSaci()` (`SECAP_RSTCTL`) arm step, the mailbox reads 0. Options to finish
are tracked in `get_pwdId.md`.

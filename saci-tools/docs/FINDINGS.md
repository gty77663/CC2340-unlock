# CC2340 debug-lock investigation — final result

## Verdict
The locked **CC2340R5 (PG2.0)** on this EDG5-0210-A is **NOT password-protected.**
`bootCfg.crc32` is valid, but `Ccfg.debugCfg.authorization` is **neither `0xA5`
(password) nor `0x5A` (open)**, so debug access is denied.

**Certain:** no password / pwdId exists and no password can unlock it
(`REQ_PWD_ID` → `NOT_ALLOWED`, mailbox proven working on other commands).

**NOT determinable (I earlier overstated this):** the exact cause. `NOT_ALLOWED`
collapses two cases the ROM makes identical — (a) a deliberate non-password
`debugCfg.authorization`, or (b) a `debugCfg`-section CRC failure
(`debugCfg.crc32` is separate from the `bootCfg.crc32` that `0x04` validated),
which §9.2 says "is interpreted as authorization = Debug not allowed."
**Neither this client nor original TI software (UniFlash/CCS) can tell (a) from
(b)** — SACI never exposes the `debugCfg` section. Distinguishing them requires
reading CCFG flash directly (needs the blocked debug access) or the original
CCFG image. Circumstantially it looks like a deliberate, intact lockdown (valid
bootCfg, CCFG flash-verify permitted, real CRCs, production part) — inference,
not proof.

Consequences (hold for both causes):
- **No password to brute-force or look up.**
- The **only** route to debug is `SACI_CMD_FLASH_ERASE_CHIP` (chip erase), which
  wipes MAIN flash **and** CCFG and destroys the firmware, then reprogram CCFG
  with debug enabled.
- `VERIFY_CCFG_SECTOR (0x11)` is permitted here (returns `CRC32_MISMATCH` vs
  dummy CRCs, not `NOT_ALLOWED`) but reveals nothing about `debugCfg` contents.

## How this was proven — a working open SACI client
`cc2340_saci.c` talks to the device's SACI mailbox over SWD using **only
documented J-Link CoreSight primitives** (`JLINKARM_CORESIGHT_ReadAPDPReg/
WriteAPDPReg`), no closed TI/SEGGER SACI flow. Live results:

```
NOP(0x01)               result=0x00                      (SUCCESS)
GET_DIE_ID(0x03)        result=0x00  dieId=5A04C0E0498C5A0000000000400070EC
GET_CCFG_USER_REC(0x04) result=0x00  (=> CCFG is VALID; 128-byte user record read)
REQ_PWD_ID(0x05)        result=0x86  (NOT_ALLOWED => authorization not 0xA5/0x5A)
```
`0x04` succeeding (needs valid CCFG) while `0x05` returns `NOT_ALLOWED` is the
exact signature of a valid CCFG with debug authorization = forbidden.

## The SEC-AP mailbox transport (reverse engineered, corrected)
Earlier notes guessed an address-latch indirection — **that was wrong.** The
truth (confirmed on hardware):

- **SEC-AP = APSEL 2.** Select bank 0 with DP `SELECT = 0x02000000`
  (IDR at bank 15 = `0x002E0000`, designer 0x17 = TI, class 0 = custom AP).
- **The DSSM mailbox is four plain AP registers in bank 0:**

  | AP reg | name  | role |
  |:-----:|-------|------|
  | 0 | **TXD**   | host writes command / parameter words |
  | 1 | **TXCTL** | bit0 `TXD_FULL`, bit1 `CMD_START` |
  | 2 | **RXD**   | host reads response words |
  | 3 | **RXCTL** | bit0 `RXD_FULL`, bit2 `CMD_WORKING`, bit3 `CMD_ERROR` |

  The `0x50000000`/`0x50000020` the SEGGER DLL shows are just its internal
  addressing for these AP registers — there is no latch.
- **Arming:** the mailbox only responds after the chip's **"reset via SEC-AP"**
  (done inside `JLINKARM_Connect()`); a plain nRESET enters SACI
  (`BOOTSTA=0x20`) but does not arm the mailbox. The client piggybacks one
  `JLINKARM_Connect()` for this single step; everything else is open code.

## Host protocol (TI GEL `cc23xx_dap_saci_util.gel`, authoritative)
```
send word : wait TXCTL.TXD_FULL==0 ; TXCTL = CMD_START (first word) else 0 ; TXD = word
read word : wait RXCTL.RXD_FULL==1 ; read RXD
first response word: [7:0]=cmdId [15:8]=seq [23:16]=result [31:24]=dataWordCount
result 0x00=SUCCESS, 0x86=NOT_ALLOWED, 0x88=INVALID_PWD, ... (see SACI_protocol.md)
```

## Device facts gathered
- DEVICEID `0x1BB8402F` (PG2.0), DEVICESTATUS `0x020D2005` (BOOTSTA `0x20` = in SACI).
- 128-bit die ID: `5A04C0E0 498C5A00 00000000 400070EC`.
- CCFG valid; user record all-zero except last word `0x15D70E0C`.
- Errata `swrz134f` has no debug/SACI/lockout advisory; no attempt throttling —
  irrelevant here since there is no password path at all.

## TI UniFlash / DSLite over J-Link — no patch needed
TI's own stack already supports SEGGER J-Link for CC23xx; "UniFlash doesn't work
with it" was a missing target-config, not a code limitation. Proven live:
`dslite.sh --config=cc2340r5_jlink.ccxml --list-cores` connects over the J-Link,
enumerates `Cortex_M0P`, and runs TI's `cc23xx_jlink.gel` (`OnTargetConnect()`).

The supporting pieces already shipped in `~/ti/uniflash_9.7.1/.../ccs_base`:
- `connections/segger_j-link_connection.xml` (`connectionType Type="JLink"`)
- `drivers/jlink{cs_dap,sec_ap,debugssm,cortexm0p}.xml` — a full J-Link driver
  set incl. the SEC-AP and the DebugSS mailbox (SACI over J-Link, TI's code)
- `cc23xx_jlink.gel` + `cc23xx_dap_saci_util.gel` (SaciReqPasswordId etc.)

Config used: `cc2340r5_jlink.ccxml` (this folder). In the UniFlash GUI pick
device CC2340R5 + connection "SEGGER J-Link" to generate the same thing; the
CC23xx GEL hotmenu (EnterSaci/ExitSaci/ChipErase) then runs TI's SACI flow
interactively. A patched binary is unnecessary and was not made.

Note: any TI tool uses the identical SACI interface, so it also sees only
`NOT_ALLOWED` and cannot differentiate deliberate-forbid vs debugCfg-CRC-failure.
`cc2340_saci.c` already reproduces TI's exact protocol; a TI binary adds
confidence, not new information. Avoid flash/erase ops on this part — chip-erase
is the only "unlock" and it destroys the firmware.

## Files (this directory)
- `FINDINGS.md` — this report (the verdict + evidence).
- `cc2340_saci.c` — the open SACI client (build/run instructions at top of file).
- `SACI_protocol.md` — SACI protocol, mailbox register map, command/result tables.
- `CC2340_lock_model.md` — full lock architecture (debug/flash/AP/lifecycle, boot timeline).
- `DECOMPILATION.md` + `pex_analysis_raw.txt` — decompilation of the J-Link
  `PCode_DevPro_TI_CC2340_PasswordAuth.pex` (kept here as the analyzed artifact).
- `cc2340r5_jlink.ccxml` — TI UniFlash/DSLite target config for CC2340R5 over J-Link.
- `cc2340_rom.bin` + `dump_rom.jlink` — verified 12 KB boot-ROM dump (`0x0F000000`)
  and the J-Link recipe that produced it.

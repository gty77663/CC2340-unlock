# CC2340 debug-AP gating — measured model

How `CCFG.permissions.allowDebugPort` and `CCFG.debugCfg.authorization` actually
gate the debug access points, established by experiment on a **blank CC2340R5**
(flashing CCFGs with `ccfg_tool.py`, raw logs in `dbg-lock-tests.txt`) and
cross-checked against the boot ROM in Ghidra. **Where the measured behavior and
TRM §8.1.8 disagree, the measurement wins.**

## Experiment

Three CCFGs flashed to a blank part, each: chip-erase → flash stub app @0x0 +
CCFG @0x4E020000 → reset → observe `ccfg_tool.py` halt probe and a fresh
`JLinkExe connect`. `allowChipErase` left ALLOW throughout (recoverable).

| Test | allowDebugPort | authorization | CFG-AP | SEC-AP | AHB-AP | J-Link auth check | InitTarget |
|------|---------------|---------------|--------|--------|--------|-------------------|-----------|
| 1 | FORBID | OPEN `0x5A` | open | open | **disabled** | `O.K.` → exit SACI → "AHB-AP disabled" | ~216 ms |
| 2 | ALLOW | FORBID `0x00` | open | open | **disabled** | "Authentication required or invalid CCFG block" | ~3.5 s |
| 3 | FORBID | FORBID `0x00` | open | open | **disabled** | "Authentication required or invalid CCFG block" | ~2.4 s |

`CFG-AP DEVICEID = 0x1BB8402F` and `DEVICESTATUS = 0x020D2005` were **identical
in all three** — the static CFG-AP registers leak nothing about the policy.

## Conclusions

1. **CFG-AP and SEC-AP are always open**, regardless of either field. J-Link
   re-enters the boot/SACI window via a SEC-AP reset on every connect, and
   boot-entry re-arms SEC+CFG-AP (`SPECIAL_AUTH_SET=0x11`) before `allowDebugPort`
   is applied. **This contradicts TRM §8.1.8** ("allowDebugPort=FORBID → not even
   CFG-AP/SEC-AP accessible"); that state only exists in a free-running app that a
   reset-driven attach never lets the device reach. So SACI is always reachable.

2. **AHB-AP (CPU/flash readout) is AND-gated by BOTH fields** — restrict either
   and AHB-AP is off. Needs `allowDebugPort=ALLOW` **and**
   `authorization ∈ {0x5A, password-authed}`.

3. **`authorization` is the dominant, always-legible gate; it is checked FIRST
   and short-circuits.** J-Link reports it directly:
   - `authorization=OPEN` → "auth required? **O.K.**", then exposes `allowDebugPort`
     as "AHB-AP disabled" (Test 1), fast.
   - `authorization=FORBID` → "**Authentication required or invalid CCFG block**",
     aborts before `allowDebugPort` is evaluated (Tests 2, 3), slow (~16×).
   - **Test 2 ≡ Test 3**: textually identical logs with opposite `allowDebugPort`
     ⇒ when `authorization=FORBID`, `allowDebugPort` is **information-theoretically
     unobservable** over the debug probe.

   Four config states → three observable outcomes (the two auth=FORBID collapse):
   | authorization | allowDebugPort | observable |
   |---|---|---|
   | open | allow | connects, AHB-AP up *(positive control, untested)* |
   | open | forbid | auth `O.K.`, AHB-AP disabled (Test 1) |
   | forbid | allow | "auth required/invalid" (Test 2) |
   | forbid | forbid | "auth required/invalid" (Test 3 — same as 2) |

## ROM mechanism (Ghidra, `cc2340_rom.bin` @ base 0x0F000000)

- **authorization read / decode** — `Boot_Main_ValidateApplyConfig`, ptr loaded
  `@0f000a90` (literal `0f000d64` = `0x4E0207D0`). `authorization==0x5A` ⇒ sets
  SRAM flag `BootState[0x10]=0x55` (`BootState=0x20000430`). Same flag also set by
  `CheckPermission(0x1c)` or a successful SACI password auth.
- **gate** — `Boot_ApplyCCFG_FlashProt_Debug @0f00109e`: call the AHB-AP enable
  **iff** `BootState[0x10]==0x55` AND `CheckPermission(0x20)`, each read **twice**
  (anti-glitch, `cmp #0x55/bne` @0f001080 & @0f001092).
- **AHB-AP enable** — `DbgSS_EnableDebugAP @0f002f6c` (was mislabeled
  `Flash_RestoreWriteProtect`; body is pure DBGSS): writes
  `SPECIAL_AUTH_SET(0x4000F204)=0xA5000020` (AHBAPEN bit5) and
  `APP_AUTH_SET(0x4000F214)=0x39000003`.
- **allowDebugPort master-off** — `@0f00107a` (just above the gate):
  `allowDebugPort!=0xA` ⇒ `SPECIAL_AUTH_SET=0xA5000040` (**DBGDIS**). DBGDIS masters
  AHB-AP off even when AHBAPEN is set → reproduces the AND-gate exactly (Test 1).

So AHB-AP ON = `AHBAPEN set` (authorization path) **AND** `DBGDIS clear`
(allowDebugPort path).

## Implications

- **Recovery is always available while `allowChipErase=ALLOW`** (SEC-AP always on →
  SACI `ERASE_CHIP`, key `0xB7E3A08F`, or J-Link's "unsecure"). All 3 tests locked
  AHB-AP but left chip-erase open, by design of `ccfg_tool.py`.
- **True brick** = `authorization` + `allowDebugPort` + `allowChipErase` all FORBID
  **and** CCFG sector write-protected.
- **EDG5 real part**: shows the `authorization=FORBID` signature (`REQ_PWD_ID=0x86`,
  no password). Per Tests 2≡3, its `allowDebugPort` is unobservable. The only
  non-destructive way to AHB-AP is to defeat the authorization decision by fault
  injection at the double-read gate (`Boot_Main` auth flag-set, or `0f001080`/
  `0f001092`) — single-shot glitches are caught by the second read.

## FI target map (where AHB-AP is enabled and what gates it)

`DbgSS_EnableDebugAP` (`0f002f6c`, writes `SPECIAL_AUTH_SET=0xA5000020` AHBAPEN +
`APP_AUTH_SET=0x39000003`) is the **only** function that turns on AHB-AP
(`0xA5000020` appears exactly once in the 12KB ROM). It has 6 gated callers.

**Boot path decision (`0f000d2a`)** — bootloader present vs not:
- bootloader (`CCFG.bootCfg.pBldrVtor` @0x4E020000 or FCFG bootloader @0x4E0003B0)
  → `0f000d36` → **Site 3** (`0f000e34`) + **FCFG**-DBGDIS (`0f000d1e`, normally ALLOW).
- no bootloader → `0f000e64` → `Boot_ApplyCCFG` (launches `pAppVtor`) → **Site 4**
  (`0f00109e`) + **CCFG-allowDebugPort**-DBGDIS (`0f00107a`).

**EDG5 (application, no custom bootloader) + the 3 bench tests take the APP path
→ Site 4 + the single DBGDIS at `0f00107a`.** Site 4 has no `allowBldr` condition,
so the bench AND-gate result is clean (no confound).

| # | call | gate (×N compares) | flag source | glitchable? |
|---|------|--------------------|-------------|-------------|
| 1 | `0f00078c` | CheckPermission(0x1c) ×2 | permission word | **easiest** (2 cmp, earliest, unconditional) |
| 2 | `0f000cac` | BootState[0x14]==0x55 ×2 | SACI tools-client/flashless | no (SACI-gated prereq) |
| 3 | `0f000e34` | sp[0] ×2 + CheckPerm(0x20) ×2; sp[0] needs auth + `allowBldr==0xA5` | BootState[0x10] + allowBldr | hard (8+ compares) |
| 4 | `0f00109e` | BootState[0x10]==0x55 ×2 + CheckPerm(0x20) ×2 | auth==0x5A or CheckPerm(0x1c) | medium (EDG5's path) |
| 5 | `0f0018b0` | SHA256(pwd)==0x55 ×2 | correct password | no (hash) |
| 6 | `0f00194e` | SHA256(key)==0x55 + erase==0 ×2 | correct key | no (hash) |

`BootState[0x10]` (0x55 = debug-authorized): default 0xA2 (`0f000a74`); set 0x55 by
`authorization==0x5A` ×2 (`0f000ab0`) or `CheckPermission(0x1c)` ×2 (`0f000a8c`).

**EDG5 glitch target (app path): a 2-coupled-fault problem** —
(1) force the Site-4 enable: beat `cmp #0x55`@`0f001080`/`0f001092` + CheckPerm(0x20)
beqs @`0f001086`/`0f001096`, or set `BootState[0x10]=0x55` upstream; **and**
(2) stop the master-off: skip DBGDIS write @`0f00107a` (or flip `cmp #0xa`/`beq`
@`0f001072`/`0f001074`) — needed only if EDG5's `allowDebugPort=FORBID`. If it's
ALLOW, (1) alone suffices. `allowDebugPort` is unobservable (see Tests 2≡3), so plan
for the 2-fault case. Site 1 (`0f00078c`) is the cheapest *enable* but still needs
(2) on the app path. All checks are double-read — a single-shot glitch beats one.

## authorization: password vs forbid is distinguishable; EDG5 = deliberate forbid

SACI `REQ_PWD_ID` (0x05): `auth=0xA5` returns the 64-bit pwdId; `auth=0x5A` returns
"open" (0 words); forbid/other returns `0x86`. EDG5 returns `0x86` ⇒ not password.
Further, `GET_CCFG_USER_REC` (0x04) requires `BootState[1] = CCFG_ValidateCrcSections(1)`
(full check incl. debugCfg CRC @0x7FC), and it SUCCEEDS on EDG5 ⇒ debugCfg CRC is
valid ⇒ `0x86` is a **deliberate FORBID authorization byte**, not a CRC artifact.
No password exists to attack; AHB-AP is simply never enabled.

See also: `FINDINGS.md`, `SACI_protocol.md`, `cc2340_saci.c` (SACI client with
`erase`), `ccfg_tool.py` (CCFG builder/flasher).

## DAP topology (from TI targetdb, `devices/cc2340r5.xml` AP baseaddrs)

| AP | APSEL | DP SELECT (bank0) | key regs |
|---|---|---|---|
| AHB-AP | 0 | `0x00000000` | CSW=0,TAR=1,DRW=3; IDR @ bank0xF reg3 |
| CFG-AP | 1 | `0x01000000` | DEVICEID@0x00, PARTID@0x04, **DEVICESTATUS@0x0C (reg3)** |
| SEC-AP | 2 | `0x02000000` | TXD/TXCTL/RXD/RXCTL = reg0/1/2/3; **RSTCTL @0x18 = bank1 reg2 (SELECT `0x02000010`)** |

- **BOOTSTA over CFG-AP (no AHB-AP needed):** `BOOTSTA = (CFGAP.DEVICESTATUS >> 8) & 0xFF`
  (TI GEL `cc23xx_xds.gel:104`). The 3 bench tests read `DEVICESTATUS=0x020D2005`
  ⇒ BOOTSTA=`0x20` ENTERED_SACI.
- **SACI arm = one write to SEC-AP `RSTCTL` (bank1, offset 0x18).** This is the
  "reset into SACI" step the J-Link DLL's connect hides (TI GEL `EnterSaci`,
  `cc23xx_dap.gel:26`). TXDPEEK@0x10 / RXDPEEK@0x14 are non-destructive mailbox peeks.
- The full SEC-AP map matches our RE (`Modules/CC23xx/CC23x0R5/AP/SECAP.xml`), confirming
  `cc2340_saci.c`'s reg0..3 decode.

## Glitch rig (Pico voltage glitcher + J-Link classify)

**`firmware-extraction/pico-glitcher/`** — RP2040 voltage glitcher. The
250 MHz DMA→PIO wavetable pulse engine (**1 sample = 4 ns**, jitter = 1 PIO cycle)
drives the crowbar. Build: on-disk Pico SDK 2.1.2 + gcc-arm 7-2018;
output **`cc2340_glitcher.uf2`**.

- **Pins (GP numbers):** `GP16` crowbar MOSFET gate on target **VDDD** (pin 28, 1.28 V;
  '1'=short rail to GND); `GP17` **nRST** (active-low, push-pull); `GP20` supply switch
  (`POWER_ON_LEVEL` #define, default high=on); `GP21` scope trigger (high over t0..end).
  GND common with target **and** J-Link.
- **J-Link wiring:** SWDIO/SWCLK/GND only — **leave J-Link RESET disconnected** so the
  Pico owns reset timing and the probe never re-locks a hit.
- **t0 = nRST release** (power stays on ⇒ HFOSC already running ⇒ low boot-start jitter;
  reset-referenced beats power-on-referenced). Wavetable sample 0 ≈ t0 (fixed ~2 cyc).
- **Serial protocol (USB CDC):** `v` ping · `s` size · `P` n+[off(4B BE),width(2B BE)]
  samples · `T` reset_assert_us,power_off_us,power_on_us (3×4B BE) · `F` flags(1B,
  bit0=POR first) fire · `R` reset-only · `C` POR/recovery · `I` idle hands-off · `O` off.
  Each replies `<letter>.`. Fire leaves target powered+running for the probe.

**`glitch_host.py`** — PC driver. Per attempt: `P`(swept offset) → `F` → **pylink raw
CoreSight, NO connect/reset**: `coresight_configure` + DP powerup (`CTRL/STAT=0x50000000`,
wait `0xA0000000`), read CFG-AP BOOTSTA, probe AHB-AP (IDR + MEM-AP flash@0x0). **AHB-AP
answering = HIT.** Writes a CSV; `--dual-gap-ns 1500` adds the 2nd Site-1 pulse.

## Static timing (reset → Site 1, `0f00078c`)

48 MHz untrimmed HFOSC (~20.8 ns/cyc), ~2.1k cyc reset-code→Site 1 ⇒ **Site 1 ≈ ~45 µs
after boot-code start** (honest band ~35–65 µs with HFOSC spread + variable VIMS/SRAM
waits). Falls inside the BOOTSTA `0x02→0x03` window. The two Site-1 guard branches
(`0f00077c`, `0f000786`) are ~1.5 µs apart (~375 samples) ⇒ two-pulse table. Sweep the
offset; characterize on the blank forbid-CCFG part first to turn ~45 µs into a measured
delay before touching EDG5.

## SWD capture analysis (swd-capture.sr) — the WORKING flow, ground truth

Capture: logic analyzer, 200 kHz sample, SWCLK=100 kHz (2x oversample => frequent
single-bit decode errors; SELECT 0x01<->0x02 bit-flips, stray FAULT/RESEND are
undersampling artifacts, not real protocol). Decoded with `sigrok-cli -P swd`.
User's manual sequence: JLinkExe erase -> ccfg_tool.py flash open CCFG -> JLinkExe erase.

DP IDCODE = 0x6ba02477. AP map confirmed: AHB-AP SELECT=0x00000000, CFG-AP=0x01000000,
SEC-AP bank0 (mailbox)=0x02000000, SEC-AP bank1 (RSTCTL)=0x02000010.

### SACI arm (the piece cc2340_saci.c outsourced to JLINKARM_Connect)
  1. SWD line reset; read IDCODE (0x6ba02477).
  2. W ABORT=0x0000001E (clear sticky errs); W CTRL/STAT=0x50000000 (CDBG/CSYS PWRUPREQ).
  3. W SELECT=0x02000010;  W AP@0x18 (reg2/AP8) = 0x0000005C   <-- RSTCTL "enter SACI" reset (CORRECTED from clean 50kHz capture; 0xFE000000 in the 2x capture was an undersample bit-error).
  4. SWD line reset (the RSTCTL reset drops the link); re-read IDCODE.
  5. W ABORT=0x1E; W CTRL/STAT=0x50000000 (re-powerup after reset).
  6. mailbox now armed on SELECT=0x02000000.
=> This can be done entirely in raw CoreSight (pylink), NO JLINKARM_Connect/InitTarget.

### Mailbox (SEC-AP bank0, SELECT=0x02000000): reg0=TXD reg1=TXCTL reg2=RXD reg3=RXCTL
  send word: wait TXCTL&1==0; W TXCTL = (first? 0x02 : 0x00); W TXD = word
  recv word: wait RXCTL&1==1; R RXD      (RXCTL: b0 RXD_FULL, b2 CMD_WORKING, b3 CMD_ERROR)
Observed commands in the capture: 0x05 REQ_PWD_ID, 0x07 EXIT_SACI_HALT,
  0x09 ERASE_CHIP (+key 0xB7E3A08F), 0x0C (program/transfer).

### Flash program (ccfg_tool.py / pylink flash_write) = AHB-AP MEM-AP, core halted
  W DHCSR(0xE000EDF0) = 0xA05F0003  (DBGKEY|C_HALT|C_DEBUGEN) -> halt core.
  Then CSW=0x23000012 (32-bit, auto-increment) + TAR + DRW streams: download a RAM
  flashloader + program flash. REQUIRES AHB-AP OPEN => only works on a BLANK/erased part.

### Why my flashing kept failing (resolved)
  I tried to flash a part that still had an app -> app launches -> ROM SACI-HALTs on
  probe -> AHB-AP FIREWALLED (all-zero reads) -> flashloader can't halt/program =>
  writes don't commit, J-Link's own verifybin reads its download buffer (false "OK").
  RELIABLE RECIPE = ERASE FIRST (blank => AHB open), THEN flash, THEN Pico GP10 test.

## SACI flash-over-mailbox commands (from swd-capture-50khz.sr, ccfg_tool.py's real mechanism)
Flashing a blank/forbidden CC2340 does NOT use AHB-AP (a blank part = auth FORBIDDEN =>
REQ_PWD_ID(0x05) returns 0x86, EXIT_SACI_HALT(0x07) denied, AHB-AP firewalled). Instead the
host programs via SEC-AP mailbox commands. PROVEN: the 0x0C payload == ccfg_open.bin exactly.
  0x0E  program app region : TX=[0x0800000E, key, addr, <512 data words=2048B>]
  0x10  verify/set region  : TX=[0x10, addr, len(0x800), zlib.crc32(2048B region)]  (CRC algo CONFIRMED: zlib.crc32, matches capture 0x1B681B9C)
  0x0C  program CCFG       : TX=[0x0C, key, <512 CCFG words>]   (CCFG @0x4E020000 implied)
  0x11  commit/finalize    : TX=[0x11, 0,0,0,0]
  0x07  EXIT_SACI_HALT
Built SACI-JLink/saci_flash.py (`prov app addr ccfg`) replicating this over raw CoreSight.

### STATUS / OPEN GAP
- erase_saci.py: WORKS (reliable, result=0x00).
- saci_flash.py app-program (0x0E)+verify(0x10): verify CRC PASSES => data reaches a buffer correctly.
- CCFG program (0x0C)+commit(0x11): all res=0x00 BUT after POR the CCFG auth does NOT take effect
  (AHB stays firewalled, BOOTSTA=0xBA, GP10 quiet). My 0x07 returns res=0x86 (capture's returned 0x00/0x01).
  => data is staged but NOT committed to flash; the flush/commit step (0x11 semantics / a missing
     finalize, or the exact 0x0E->0x10->0x0C->0x11->0x07 state machine) needs ROM decode (Ghidra).
- NOTE: all readback is blocked because a non-open CCFG firewalls AHB; only GP10 (toggle) or the
  SACI 0x10 verify can confirm, and 0x10 verify may read the staging buffer, not flash.

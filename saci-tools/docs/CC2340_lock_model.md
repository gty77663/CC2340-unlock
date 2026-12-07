# CC2340 (CC23x0) lock model — what locks, where, when, how

All refs are to TI SWCU193A. "Robust encoding": security fields use `0xA`=ALLOW
(permissions) / `0xA5`,`0x5A` (debug) and treat **any other value, including a
CRC/integrity failure, as the locked/forbidden state** — a bit-flip fails safe.

## 1. Where locks are configured (the three config stores + the HW enforcer)

| Store | Who writes it | Role |
|------|---------------|------|
| **FCFG** (Factory Config) | TI, at manufacture; user-read-only | Outermost gate. `FCFG.permissions.*` (allowChipErase, allowFlashProgram, allowFlashVerify…) and `FCFG.lifeCycle`. A SACI op needs **both** FCFG **and** CCFG to allow it. |
| **CCFG** (Customer Config) | User, in a dedicated flash sector | The main security config (see §2). Validated by per-section CRC32. |
| **SCFG** (Secondary Config) | User (some variants) | Extra config; own SACI program/verify cmds (0x1A/0x1B). |
| **DBGSS AP-firewall regs** (`SPECIAL_AUTH` @ `0x4000F200`, bits AHBAPEN/CFGAPEN/SECAPEN/DFTAPEN) | Boot ROM | The actual hardware enforcement point. **"Configured and locked during device boot"** (§5.10.15–18) — set from CCFG/auth result, then frozen until next boot. |

## 2. CCFG sections and the locks each one carries (§9.2)

- **`bootCfg`** — `pBldrVtor`, `pAppVtor`, `crc32`. `crc32` invalid ⇒ CCFG treated
  as invalid ⇒ device falls into SACI; most SACI ops become NOT_ALLOWED.
- **`permissions`** (each field `0xA`=ALLOW else forbid):
  - `allowDebugPort` — enable the **SWD port at all**.
  - `allowChipErase` — allow `FLASH_ERASE_CHIP` (SACI/bootloader).
  - `allowFlashProgram` — allow flash programming (reset to ALLOW after a chip erase).
  - `allowFlashVerify` — allow `VERIFY_*`.
  - `allowReturnToFactory` — allow RTF (failure-analysis erase path).
  - `allowToolsClientMode` — allow flashless test/tools mode.
- **`debugCfg`** — the **CPU-debug** lock:
  - `authorization` — `0xA5`=password required, `0x5A`=open, **anything else / CRC
    fail = forbidden**.
  - `pwdId[8]` (public 64-bit label), `pwdHash[32]` (SHA-256 of password), `crc32`.
  - `allowBldr` — may the **bootloader** be debugged.
- **`flashProt`** — flash write/erase protection, **applied before bootloader/app
  entry**:
  - `writeEraseProt.mainSectors0_31` (per-sector bitmask, `0`=protected),
    `mainSectors32_255` (per 8-sector group), `auxSectors.ccfgSector`,
    `auxSectors.fcfgSector`. Default = protected.
- **`misc`** — `saciTimeoutExp`/`saciTimeoutOverride` (how long SACI waits:
  `(2^exp)*64 ms`, default ~1 s).

## 3. The lock *types* (independent axes)

1. **SWD-port lock** — `permissions.allowDebugPort=FORBID` ⇒ the whole SW-DP is
   disabled at boot; not even CFG-AP/SEC-AP respond (§8.1.8).
2. **CPU-debug (AHB-AP) lock** — `debugCfg.authorization`. AHB-AP opens only if
   `0x5A`, or after a correct `SUBMIT_AUTH` password when `0xA5` (§8.3.2.2).
3. **AP firewall (hardware)** — `SPECIAL_AUTH` reflects 1+2 and is frozen for the
   boot session.
4. **Flash write/erase protection** — `flashProt.writeEraseProt` per sector.
5. **CCFG self-protection (permanence)** — protect the CCFG sector itself
   (`writeEraseProt.auxSectors.ccfgSector=0`). Combined with debug-disable this
   gives **permanent** lock: BSL/app can't rewrite the policy (§5.6, §8).
6. **SACI-operation gates** — allowChipErase / allowFlashProgram / allowFlashVerify
   / allowReturnToFactory / allowToolsClientMode, each **AND-ed with FCFG**.
7. **Lifecycle gating** — `FCFG.lifeCycle` (e.g. RETEST/RTF) controls which
   management modes/commands exist at all.
8. **Bootloader-debug lock** — `debugCfg.allowBldr`.

## 4. WHEN each lock is applied — the boot timeline (§8.1, Fig 8-1)

```
RESET released  (BOOTSTA 0x00)
  │  IceMelter watches SWDIO in every power state except reset (even shutdown)
  ▼
Critical HW trims: SRAM repair(0x02) → flash/osc/ref/pmu trims(0x03) → remaining trims
  │  [Flashless-test branch: "Isolate Flash (R/W) and open debug" -> run from SRAM,
  │   gated by CCFG blank or allowToolsClientMode]
  ▼
Determine CCFG validity (bootCfg.crc32)
  ▼
IF SWD connection detected  ──►  ENTER SACI  (BOOTSTA 0x20 BOOT_ENTERED_SACI)
  │     • SEC-AP DSSM mailbox live; CFG-AP readable
  │     • waits saciTimeout (def ~1s) or until a SACI cmd; SRAM cleared on entry/exit
  │     • debug auth negotiated here: REQ_PWD_ID / SUBMIT_AUTH vs debugCfg.authorization
  ▼
APPLY LOCKS before leaving boot into bootloader/application:
  1) flashProt.writeEraseProt  → flash sector write/erase protection latched
  2) debug decision → AHB-AP enabled iff authorization==0x5A or auth passed
  3) SPECIAL_AUTH (AP firewall) written AND LOCKED:
        - allowDebugPort==FORBID  → SW-DP disabled: CFG-AP+SEC-AP now dead too
        - else CFG-AP/SEC-AP stay up; AHB-AP per the debug decision
  ▼
Enter bootloader (pBldrVtor, BOOTSTA 0x80/0x81) or application (pAppVtor, 0xC0/0xC1)
```

Key ordering facts:
- **SACI is entered *before* the final lock-down**, which is why a locked part
  still answers CFG-AP/SEC-AP and device-management commands.
- Debug/flash locks are **latched once per boot** and frozen (`SPECIAL_AUTH`
  "configured and locked during device boot"); changing them needs a reboot with
  changed CCFG.
- `BOOTSTA[7:6]` is **sticky** and readable via CFG-AP even when CPU debug is off.

## 5. Mapping to THIS device (EDG5-0210-A, CC2340R5)

Observed (see `FINDINGS.md`): CFG-AP + SEC-AP respond, SACI reachable, `REQ_PWD_ID
→ NOT_ALLOWED`, AHB-AP disabled.

- `permissions.allowDebugPort` = **ALLOW** (else we couldn't read DEVICEID or
  reach SACI at all) → the SWD *port* is open for device management.
- `debugCfg.authorization` = **not 0xA5/0x5A** (or debugCfg CRC fail) → the
  **CPU-debug / AHB-AP axis is locked**; no password path exists.
- So the lock in effect is axis **#2 (CPU-debug), not #1 (SWD-port)** — a
  "debug-disabled, management-still-reachable" production lockdown. Whether it's
  deliberate DBGFORBID or a debugCfg-CRC failure is not externally observable
  (§ FINDINGS.md). Flash-protection and CCFG-permanence axes are not observable
  over SACI either.

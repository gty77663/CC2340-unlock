# PCode_DevPro_TI_CC2340_PasswordAuth.pex — decompilation notes

## What this file is

A **SEGGER J-Link "PCode" executable** (`.pex`, magic `PCV2` = *PCode V2
container, format v1.00*). It is **not** an ARM/Thumb firmware image — it is
bytecode for the little stack/register virtual machine built into
`libjlinkarm.so` (entry points `JLINKARM_PCODE_Exec` / `JLINKARM_PCODE_Assemble`
/ `JLINKARM_PCODE_Compile`). J-Link Device Programming (`DevProExe`, J-Flash,
the `JLINK_GetPCode`/`EXEC Pcode` command) loads such a script and runs it on
the **host PC** to drive a target over SWD/JTAG.

This particular script implements **password-based debug authentication for the
TI SimpleLink CC2340** (CC23xx) family, talking to the chip's **SACI** (Secure
Application Command Interface) bootloader ROM. It is a verbatim copy of
`/opt/SEGGER/JLink_V990/Script/PCode_DevPro_TI_CC2340_PasswordAuth.pex`.

> Honest scope note: the PCode instruction set is SEGGER-proprietary and
> undocumented. The **container, symbol/import table, data layout and string
> pool are fully decoded** below, and the **behaviour is reconstructed with high
> confidence** from the symbols, the host-API imports and the exact message
> strings each routine references. A byte-exact, instruction-level listing would
> require reversing the VM's opcode table out of `libjlinkarm.so` (feasible but
> a separate, larger effort). The raw bytecode is preserved in
> `pex_analysis_raw.txt`.

## Container format (PCV2 v1.00)

Validated by diffing the whole `.pex` corpus in `.../JLink_V990/Script/`.

| Offset | Field | Value here | Meaning |
|-------:|-------|-----------|---------|
| 0x00 | magic | `PCV2` | container id |
| 0x04 | u16 version | 0x0100 | format 1.00 |
| 0x08 | u32 | 0xDB | name/symbol-table length |
| 0x0C | u32 | **4** | number of symbols/functions |
| 0x10 | u32 | 0xB0 (176) | size of zero-init data/variable (BSS) section |
| 0x18 | u32 | 1 | flags/caps |
| 0x24.. | func table | offs `0xA9A, 0xFE2, 0x10AE, 0x1156` (+counts 25,42,60) | per-function code offsets |
| 0x40 | — | | start of symbol + string pool |

Layout of the file body:

```
0x0040 .. 0x0837   symbol/import table + string pool (65 strings)
0x0838 .. 0x093B   zero-filled data / variable (BSS) area  (~256 B scratch, incl. password buffer)
0x093C .. 0x129F   bytecode for the 4 functions
```

## Symbol table (0x40)

Each entry is `name\0` followed by a few metadata bytes (kind, arg-count, and a
code entry offset). The `PasswordAuthentication` entry, for example, embeds the
little-endian entry address **0x0FF4**.

| Symbol | Kind | Role |
|--------|------|------|
| `PasswordAuthentication` | exported entry (`0x0FF4`) | main routine the J-Link action invokes |
| `_GetPassword` | internal, 1 arg | load + validate the password from file |
| `_DebugSubmitAuth` | internal | run the SACI authentication transaction |
| `_OutputResponseError` | internal, 1 arg | map a SACI response code → message |
| `SYS_FILE_ReadChunk` | **import** (host API) | J-Link host file-read callback |

`SYS_FILE_ReadChunk` is one of the host file API callbacks the VM exposes to
scripts (siblings in `libjlinkarm.so`: `SYS_FILE_Open/Read/ReadChunk/GetSize/
SetPos/Write/Close/DecodeBase64`). The script reads the password file through
the *host*, not the target.

## Reconstructed behaviour (pseudocode)

```c
// ---- entry point invoked by J-Link Device Programming ----
int PasswordAuthentication(void) {
    Report("Executing reset via SEC-AP in order to enter SACI mode...");
    if (reset_via_SEC_AP() != OK) { Report("  Error:"); return FAIL; }
    Report("  O.K.");

    // --- identify silicon ---
    Report("Getting device information...");
    if (!cfg_ap_present())      Report("  No CFG-AP detected.");
    devid = read("CFG-AP DEVICEID");
    switch (silicon_rev(devid)) {         // PG1.01 / PG1.1 / PG1.11 / PG1.2 / PG2.0 / PG2.1
        ...
        default: Report("Error: Unknown silicon revision detected <devid>");
    }
    read("CFG-AP DEVICESTATUS");
    if (!sec_ap_present())       Report("  No SEC-AP detected.");

    // --- load password supplied by the user ---
    pwFile = GetConfigVal("PasswordFile");
    if (pwFile == NULL) { Report("Error: 'PasswordFile' not specified."); return FAIL; }
    if (_GetPassword(pwFile) != OK) {                 // reads + validates
        Report("Error: Failed to read data from file: <pwFile>");
        return FAIL;
    }

    // --- authenticate over SACI ---
    Report("Debug Submit Authentication ...");
    rc = _DebugSubmitAuth(password, passwordLen);     // SACI transaction
    _OutputResponseError(rc);                          // prints the mapped message

    if (rc == 0 /* Command executed successfully */) {
        Report("Password authentication successful!");
        Report("Executing exit SACI mode sequence...");   // re-enable AHB-AP / debug
        Report("Checking if AHB-AP is enabled...");
        return OK;
    } else {
        Report("Password authentication failed!");
        return FAIL;
    }
}

// ---- helper: read the password blob from the host file ----
int _GetPassword(const char *path) {
    f = SYS_FILE_Open(path);
    n = SYS_FILE_ReadChunk(f, buf, MAX);              // host-side file read
    SYS_FILE_Close(f);
    if (n <= 0 || n invalid) { Report("Error: Invalid password lenght!"); return FAIL; }
    Report("Password length (bytes): <n>");
    Report("Password data (hex): <hexdump(buf,n)>");
    passwordLen = n;  memcpy(password, buf, n);
    return OK;
}

// ---- helper: the SACI command/response handshake ----
int _DebugSubmitAuth(const u8 *pw, int len) {
    // build + issue the SACI "submit authentication" command, then:
    if (!_SACI_WaitForTxDataEmpty())   fail("_SACI_WaitForTxDataEmpty: Timeout (error)");
    // ...send command/payload...
    if (!_SendCMD())                   fail("_SendCMD: Timeout (error)");
    if (!_SACI_WaitWhileCmdWorking())  fail("_SACI_WaitWhileCmdWorking: Timeout (error)");
    if (!_SACI_WaitForRxDataReady())   fail("_SACI_WaitForRxDataReady: Timeout (error)");
    return read_saci_response_code();                 // 0 = success
}

// ---- helper: SACI response-code -> message ----
void _OutputResponseError(int rc) {
    Report("  " + SACI_RESPONSE_STRINGS[rc]);         // table below
    // rc != 0 also appends "Unspecified response from device: <rc>" when unknown
}
```

## SACI response-code table (from the string pool)

These are indexed by the response byte the CC2340 SACI ROM returns:

| rc | Message |
|---:|---------|
| 0 | Command executed successfully |
| 1 | Invalid command ID |
| 2 | Invalid address parameter |
| 3 | Invalid size parameter |
| 4 | Invalid key parameter |
| 5 | Flash hardware FSM error |
| 6 | Parameter data buffer overflow (host must slow down) |
| 7 | Command is not allowed due to restrictions |
| 8 | Calculated CRC32 does not match expected CRC32 |
| 9 | Invalid password parameter |
| 10 | Blank check detected one or more flash bits that were zero |
| 11 | Invalid auth level parameter |
| 12 | Invalid auth configuration |
| 13 | Challenge response verification failed |
| 14 | Calculated key hash does not match the expected key hash |
| 15 | HSM failed to boot |
| 16 | HSM FW update failed due to invalid HDR contents |
| 17 | HSM FW update failed due to invalid version number (anti-rollback) |
| 18 | HSM FW update failed during signature verification or decryption |
| 19 | Unspecified command failure |

## How it is used (practical)

In a J-Link / J-Flash Device Programming project the script is wired to the
"password authentication" action, and the password blob is pointed to by a
config value named **`PasswordFile`** (e.g. `-SetCconfigVal "PasswordFile=..."`
or the equivalent project setting). The script resets the CC2340 into SACI
mode, submits the password, and — on success — exits SACI mode leaving the
AHB-AP (debug) enabled so you can connect/flash.

## What language is this, exactly?

Confirmed by the language prelude embedded in `libjlinkarm.so` (constants like
`__constant U32 ARM11 = 0x0BFFFFFF;` and C prototypes like
`int JLINK_MEM_Read(U32 Addr, U32 NumBytes, U8* pData);`):

- **Source language:** SEGGER **"J-Link PCode" / J-Link Script Language** — a
  restricted **C-like** language (types `U32/U16/U8/int/char`, `__constant`,
  functions, an entry routine, and a fixed built-in API: `JLINK_MEM_Read`,
  `JLINK_CORESIGHT_ReadDAP`, `JLINK_GetConfigData`, `JLINK_ExecCommand`,
  `SYS_FILE_*`, `Report`, …). It is the same API documented in the "J-Link
  Script Files" chapter of UM08001, but here **compiled** rather than interpreted
  from text.
- **Compiled form (this `.pex`):** **bytecode** for SEGGER's own stack/register
  **virtual machine**, wrapped in the `PCV2` container and executed on the host
  by `JLINKARM_PCODE_Exec`. Toolchain entry points in the DLL:
  `JLINK_PCODE_Compile` (C-like source → bytecode) and `JLINKARM_PCODE_Assemble`
  (PCode assembly text → bytecode).
- **It is NOT** ARM/Thumb machine code, and **not** any standard VM (not JVM,
  WASM, Lua, .NET IL, or eBPF). The opcode set is proprietary and undocumented.

## Can it be loaded in Ghidra?

Not usefully out of the box. Ghidra has no processor module or loader for
SEGGER PCode, so importing the `.pex` as a raw binary yields only the bytes, the
`PCV2` header and the string pool — no disassembly, no decompilation (the
decompiler only runs on supported processors). Making Ghidra understand it would
require writing **(1)** a loader for the PCV2 container and **(2)** a SLEIGH
processor module for the PCode ISA — which first requires recovering the opcode
set (see below).

## Can an *exact* decompilation be produced?

- **Back to original C source: no.** That source is not in the file; compilation
  dropped comments, local names and types. Only a few symbols survived
  (`PasswordAuthentication`, `_GetPassword`, `_DebugSubmitAuth`,
  `_OutputResponseError`, import `SYS_FILE_ReadChunk`). No compiled binary can be
  turned losslessly back into its source, and there is no public ISA spec here.
- **An exact instruction-level disassembly: possible, but it is a build.** Two
  routes:
  1. **Differential assembly (cleanest):** `JLINKARM_PCODE_Assemble` is exported.
     Link a small C harness against `libjlinkarm.so`, assemble known PCode-asm
     snippets, and diff the emitted bytes to recover the opcode encoding using
     SEGGER's own assembler as ground truth.
  2. **Static RE of the interpreter:** locate the opcode dispatch switch inside
     `libjlinkarm.so` and decode each handler (harder; 30 MB stripped lib).
- **What is exact already:** the container, symbol/import table, data layout and
  full string pool here, plus the behavioural pseudocode above expressed in terms
  of the real J-Link API — accurate as logic, not as literal instructions.

## Files

- `PCode_DevPro_TI_CC2340_PasswordAuth.pex` — original bytecode.
- `pex_analysis_raw.txt` — full decoded header, symbol/string pool, and raw
  annotated hexdump of the bytecode region.
- `DECOMPILATION.md` — this report.

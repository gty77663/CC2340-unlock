# Ghidra memory map from TI headers

Builds the CC23x0 peripheral memory map in Ghidra the way the SVD-Loader plugin
does from an `.svd` — except TI publishes **no SVD** for CC23x0, only the
driverlib register headers (`hw_*.h`). These scripts parse those headers instead.

Scripts:
- **`TiMemMapFromHeaders.java`** — the generic pass. Every peripheral whose
  header has `_O_` register defines. Runs in any Ghidra, no Python needed.
  Compile-verified against this machine's Ghidra 12.1.4 (Java 21).
- **`TiConfigAndCoreMap.java`** — the companion for what the generic pass can't
  do from `_O_` defines: the **CCFG/FCFG** config structs (field layout
  hard-coded, offsets cross-checked against the ROM) and the **`0xE00xxxxx`
  core space** (CPU_BPU, CPU_SCS = NVIC/SysTick/SCB/DCB/SCSCS, CPU_ROM_TABLE).
- `ti_memmap_from_headers.py` — the generic pass in Jython, needs Ghidra started
  with **PyGhidra** (if you see "Python is not available", use the Java scripts).

Run both Java scripts for full coverage; order doesn't matter (each reuses
blocks the other made).

## What it does

For every peripheral in `hw_memmap.h` it:
- creates an **uninitialized, volatile R/W memory block** at the base address,
- **labels every register** `PREFIX_REG` at `base + offset`,
- puts the register description + decoded bitfields (`[hi:lo] NAME`) in a
  **plate comment**,
- (optional) drops an undefined dword at each register address.

Dry-run over this device's headers: **42 blocks, ~1298 registers labelled.**
Covers the security-relevant blocks: `DBGSS` (SPECIAL_AUTH…), `VIMS`
(WEPRA/B/AUX), `FLASH`, `PMCTL` (BOOTSTA), `CLKCTL`, plus `CCFG`/`FCFG`.

## Headers

Bundled in `ti_headers/` (49 files, fetched from TI's open SDK repo,
`source/ti/devices/cc23x0r5/inc/`). To refresh:

```
B=https://raw.githubusercontent.com/TexasInstruments/simplelink-lowpower-f3-sdk/main/source/ti/devices/cc23x0r5/inc
curl -s "$B/hw_memmap.h" -o ti_headers/hw_memmap.h   # etc.
```

## Run it

1. In Ghidra, open the target program (e.g. `cc2340_rom.bin`).
2. Window → **Script Manager** → **Manage Script Directories** (top-right
   bundle-list icon) → add this `ghidra/` folder → refresh.
   (Or copy `TiMemMapFromHeaders.java` into `~/ghidra_scripts/`, which is already
   on the default list.)
3. Run **`TiMemMapFromHeaders.java`** (category `CC23x0`). Ghidra compiles it on
   the spot.
4. When prompted, pick the `ti_headers/` directory (or set `HEADER_DIR` at the
   top of the script to skip the prompt).

Everything happens in **one transaction** — a single Undo reverts the whole map.

## Notes / limits

- **Skips** `0xE0000000+` (ARM Cortex-M core / SCS space) so it doesn't fight
  Ghidra's own ARM model; and skips any base that overlaps an existing block
  (FLASH_MAIN/ROM/SRAM), labelling registers into those if present.
- **`CCFG`/`FCFG`** are C `struct` typedefs (config layout), not register-offset
  defines — so the generic pass makes the block but no field labels.
  **`TiConfigAndCoreMap.java`** fills them from a hard-coded field table taken
  from `hw_ccfg.h`/`hw_fcfg.h`, with offsets cross-checked against the ROM
  (e.g. `FCFG.criticalTrim.crc32 @0x3C` == ROM `CRC32(FCFG,0x3C)`;
  `CCFG.debugCfg.authorization @0x7D0`, `pwdHash @0x7DC`; `flashProt @0x20`
  -> `VIMS.WEPRA/B/AUX`). Key constants: `CCFG_DBGAUTH_REQPWD=0xA5`,
  `_DBGOPEN=0x5A`, `_DBGFORBID=0x00`, `CCFG_PERMISSION_ALLOW=0xA`.
- **`0xE00xxxxx` core space** is skipped by the generic pass (it would fight
  Ghidra's own ARM model and the sub-blocks overlap). `TiConfigAndCoreMap.java`
  makes `CPU_BPU` (0xE0002000), one `CPU_SCS` block (0xE000E000, holding
  NVIC/SysTick/SCB/DCB/SCSCS), and `CPU_ROM_TABLE` (0xE00FF000), labelling each
  register at its absolute address. If your import already added a Cortex-M SCS
  block, those bases are reused instead of recreated.
- Re-running is safe: existing blocks are detected and just re-labelled.
- Config knobs at the top of the script: `HEADER_DIR`, `SKIP_ADDR_AT_OR_ABOVE`,
  `DEFAULT_PERIPH_SIZE`, `MAKE_DATA`.

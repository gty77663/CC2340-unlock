# CC2340 debug-lock research

Reverse-engineering notes, firmware, and tooling for a voltage-glitch flash extraction of a
debug-locked TI **CC2340R5**. The attack recovers the full 512 KB flash and the CCFG from a part
with the SWD debug port fused off (`allowDebugPort = FORBID`), by glitching the boot ROM's
flash-isolation path at the moment it enters SACI TOOLS mode. Because the vulnerable code lives in
the shared boot ROM, the same offset/width carries across the CC2340R family — see
`writeup/BLOGPOST.md`.

**Status:** working, end-to-end, on a real locked part. See `writeup/extraction-log.txt`.

## Where things are

| path | what's in it |
|-|-|
| `writeup/` | `BLOGPOST.md` — the writeup (the ROM, SACI, the two instructions that matter for the glitch, the characterization). `extraction-log.txt` — a full extraction run against a real locked part. |
| `CC2340-ROM/` | Boot ROM binary (`cc2340_rom.bin`) and FCFG, plus the Ghidra project reversing it. Ghidra scripts live in `ghidra-scripts/`. |
| `charapp/` | Container for the CCStudio `charapp` project; `charapp/README.md` explains what it is and how to open it. The CCStudio project itself lives in `charapp/charapp/` (one level deeper so CCStudio sees `charapp/` as a non-project container folder). Pre-built firmwares and CCFG lock-state variants (`ccfg_open.bin`, `ccfg_forbid.bin`, `ccfg_noapp.bin`, `ccfg_open_inf.bin`, `ccfg_both_forbid.bin`) live in `charapp/charapp/artifacts/`, used to provision bench parts into known lock states. |
| `docs/` | TI reference docs — CC2340R5 TRM (`swcu193a.pdf`), datasheet (`cc2340r5.pdf`), errata (`swrz134f.pdf`). |
| `firmware-extraction/pico-glitcher/` | RP2040 (Pi Pico) voltage glitcher: firmware + `glitch_host.py`. Drives SWD / SACI / AHB-AP and the DMA/PIO glitch engine, and runs the send-anchored extraction pipeline. Pinout below. |
| `saci-tools/` | SACI / J-Link Python and C tools — see below. |

## Glitcher pinout

Pi Pico GPIO → target. Authoritative in `firmware/main.cpp` and `firmware/swd.h`:

| GPIO | signal | notes |
|-|-|-|
| GP16 | crowbar MOSFET gate | SI2302 gate; `1` shorts target VDDD (pin 28 / D5, 1.28 V) to GND |
| GP17 | RESETN | target reset, active-low, push-pull |
| GP20 | supply-switch enable | high = target powered (a POR must drop VDDS < 1.0 V) |
| GP18 | SWCLK | Pico-driven debug clock |
| GP19 | SWDIO | debug data |
| GP10 | trigger-in (DIO24) | charapp calibration only; a locked target exposes no such pin |
| GP21 | scope sync | held high across the glitch window (DSO aid) |

## Quickstart (locked target)

```bash
cd firmware-extraction/pico-glitcher
# flash firmware/ with the Pico SDK, or use the prebuilt cc2340_glitcher.uf2
./glitch_host.py --port /dev/ttyACM0 --saci-probe            # characterize the part
./glitch_host.py --port /dev/ttyACM0 --swd-pio \
    --pipeline --pipeline-anchor send \
    --pipeline-offset-ns 17960 --pipeline-width-ns 16 --pipeline-retries 200 \
    --pipeline-flash flash.bin --pipeline-ccfg ccfg.bin       # glitch, then dump on OPEN
```

See the writeup for the offset/width windows and the send-anchor rationale.

## saci-tools/ contents

Current working tools:

| file | purpose |
|-|-|
| `saci_probe.py` | Chip characterization via raw-CoreSight SACI. Reports authorization state, allowFlashVerify, allowFlashProgram (indeterminate under WEPRA-lock), allowToolsClientMode. Blank-sector sweep. See the blog post for the probe sequence and the TOOLS_CLIENT ordering gotcha. |
| `saci_flash.py` | Provisioning — PROG_MAIN + PROG_CCFG with the `0xB7E3A08F` flash key. Used by `prov` subcommand to write charapp + CCFG onto a freshly-erased bench part. |
| `cc2340_saci` (C) | C SACI client via libjlinkarm. Includes the keyed chip-erase (SACI 0x09 with `0xB7E3A08F`). |
| `ccfg_tool.py` | CCFG builder with correct CRC32s over the four sections. Also flashes via the J-Link flashloader. |
| `verify_ccfg.py` | CCFG sector verify oracle — SACI `FLASH_VERIFY_CCFG_SECTOR` (0x11). Confirms a full-CCFG hypothesis in one query via the aggregate AND of four part CRCs. |
| `run_app.py` | `EXIT_SACI_RUN` (SACI 0x15) to launch the app under probe. |
| `cc2340r5_jlink.ccxml` | CCStudio target configuration for the J-Link EDU Mini. |
| `dump_rom.jlink` | JLinkExe script to read the 16 KB ROM. |

Characterization scripts for the J-Link path (FCFG reads via tools-client AHB, Pico serial helper) were moved to `archive/early-experiments/` once the Pico pipeline covered their jobs end-to-end.

### saci-tools/docs/

Analysis notes written during reversing:

- `FINDINGS.md` — early SACI protocol reverse-engineering notes.
- `CC2340_lock_model.md` — the lock architecture as I understood it in late November.
- `debug-ap-gating-findings.md` — measured AHB-AP gate structure.
- `SACI_protocol.md` — SACI wire format (now mostly subsumed by TI's own GEL).
- `DECOMPILATION.md` — Ghidra decompilation notes.
- `dbg-lock-tests.txt` — running test log.
- `pex_analysis_raw.txt` + `PCode_DevPro_TI_CC2340_PasswordAuth.pex` — reference material from TI's PCode DevPro password-auth demo.

### saci-tools/captures/

Pulseview captures of real SACI sessions on the wire:

- `swd-capture.sr` / `swd-capture.pvs` — early capture.
- `swd-capture-50khz.sr` / `swd-capture-50khz.pvs` — slower capture of the same flow (what `saci_flash.py` was reverse-engineered from).

### saci-tools/archive/early-experiments/

22 Python scripts from early bring-up and characterization (late November / early December) —
SACI bring-up attempts, FCFG reads via tools-client AHB, a standalone Pico serial helper, and
assorted one-off probes. Superseded by `saci_probe.py`, `saci_flash.py`, and the Pico pipeline
in `glitch_host.py`. Kept for reference but not on the working path.

## Local setup

Open `charapp/` in VS Code when working on the CCStudio project (debug + build):

```bash
code <path-to-CC2340-unlock>/charapp
```

See `charapp/README.md` for why the open point is `charapp/` and not the inner `charapp/charapp/`.
Open the repo root (`code <path-to-CC2340-unlock>`) for the glitcher firmware or saci-tools.

The CCStudio debug launch configs (`charapp/.vscode/launch.json`) point at the J-Link GDB server
and an ARM `gdb` via two env vars so no machine-specific paths live in the repo. Set them to your
own install locations — for example, on this bench:

```bash
export JLINK_GDB_SERVER=/opt/SEGGER/JLink/JLinkGDBServerCLExe
export ARM_GDB=/opt/gcc-arm/gcc-arm-none-eabi-7-2018-q2-update/bin/arm-none-eabi-gdb
```

Put them in `~/.profile` (or the equivalent) so VS Code sees them at launch.

## Notes

- Boot ROM is public. `cc2340_rom.bin` in `CC2340-ROM/` was extracted from an unlocked dev board via J-Link AHB-AP reads from `0x0F000000`. No special tooling required.
- Flash key is `0xB7E3A08F`. Sending a wrong value in word 1 of SACI `PROG_MAIN`/`PROG_CCFG` tamper-erases the chip. See the blog post.
- The probe script must send `TOOLS_CLIENT` last — TOOLS tier sandboxes subsequent flash operations into silent mailbox hangs.

# saci-tools

J-Link-driven Python and C tools for talking SACI (Secure ARM Core Interface) to a CC2340R5 over
SWD. These are the bench-provisioning / characterization / reverse-engineering tools — the ones you
use with a J-Link + an unlocked or blank dev board. For the attack path against a *locked* part,
see `../firmware-extraction/pico-glitcher/glitch_host.py`.

Every Python script here uses the `pylink` SDK against an attached J-Link EDU Mini. The two that
don't are `ccfg_tool.py` (pure-Python CRC/CCFG builder, J-Link optional) and `pico_ctl.py`
(archived — moved to `archive/early-experiments/` once `glitch_host.py` covered the Pico control
job).

## Working scripts

| file | what it does |
|-|-|
| `saci_probe.py` | Chip characterization via raw-CoreSight SACI. Reports authorization state, `allowFlashVerify`, `allowFlashProgram` (indeterminate under WEPRA-lock), and `allowToolsClientMode`. Includes the blank-sector sweep. See the blog post for the probe sequence and the `TOOLS_CLIENT`-must-be-last ordering gotcha. **This is the canonical probe implementation**; the Pico `--saci-probe` path is a port of it. |
| `saci_flash.py` | Provisioning — raw-SACI `PROG_MAIN` + `PROG_CCFG` with the `0xB7E3A08F` flash key. `prov` subcommand writes charapp + CCFG onto a freshly-erased bench part in one capture-matching sequence (`0x0E` app → `0x10` verify → `0x0C` ccfg → `0x11` commit → `0x07` exit). The wire sequence was reverse-engineered from `captures/swd-capture-50khz.sr`. |
| `ccfg_tool.py` | CCFG builder — Python replica of a tiny subset of SysConfig. Builds a CRC-correct CCFG image with the debug-relevant fields you choose, and can flash it + probe what debug state comes up after reset. Standalone (no J-Link required for build; J-Link only for the `--flash` subcommand). |
| `verify_ccfg.py` | CCFG sector verify oracle — SACI `FLASH_VERIFY_CCFG_SECTOR` (cmd `0x11`). The chip-side oracle is an aggregate-AND of the four part CRCs (`bootCfg`, `central`, `userRec`, `debugCfg`), so you can confirm a full-CCFG hypothesis in one query but can't recover a single unknown part on its own. |
| `run_app.py` | `EXIT_SACI_RUN` (SACI `0x15`) — launches the app at `CCFG.pAppVtor` under the probe so you can watch it run. |
| `cc2340_saci` (+ `.c`) | C SACI client via `libjlinkarm`. 164 lines. Has the keyed chip-erase (SACI `0x09` with `0xB7E3A08F`). Build instructions at the top of the `.c`; needs the J-Link SDK path exposed via `$JLINK_SDK`. |
| `cc2340r5_jlink.ccxml` | CCStudio target configuration for the J-Link EDU Mini. |
| `dump_rom.jlink` | JLinkExe script to read the 16 KB boot ROM (`0x0F000000` → `0x0F002FFF`) from an unlocked dev board. |

## docs/

Analysis notes written during reverse-engineering — informal, in the voice of whoever wrote each
one as they figured things out. `FINDINGS.md`, `CC2340_lock_model.md`, `SACI_protocol.md`,
`debug-ap-gating-findings.md`, `DECOMPILATION.md`, `dbg-lock-tests.txt`, and reference material
(`PCode_DevPro_TI_CC2340_PasswordAuth.pex` + `pex_analysis_raw.txt`) from TI's PCode DevPro
password-auth demo. The blog post (`../writeup/BLOGPOST.md`) supersedes most of this, but these
notes capture intermediate steps the writeup compresses or skips.

## archive/early-experiments/

22 one-off probes from the "trying to get SACI to speak" phase (late November / early December).
Superseded by `saci_probe.py`, `saci_flash.py`, and the Pico pipeline in `glitch_host.py`. Kept for
reference — several of them hit dead ends that are instructive, and the blog post occasionally
cites what they tried. Not on the working path; most will fail outright today (e.g. the ones that
assumed tools-client AHB would relay what the glitch now opens via unlocked AHB-AP).

## captures/

PulseView `.sr` + saved view `.pvs` captures of real SACI sessions on the wire, from a Saleae clone
on SWCLK/SWDIO. Used to reverse-engineer the SACI framing and to verify the Pico-driven SWD
transport byte-for-byte against what the J-Link does.

- `swd-capture.sr`, `swd-capture-50khz.sr` — early reference captures. The 50 kHz one is what
  `saci_flash.py`'s raw provisioning sequence was reconstructed from.
- `jlink-pico-por-pico.sr` — the J-Link's dormant-wake sequence followed by a Pico attempt that
  doesn't wake the DP on its own. Shows why the Pico firmware had to implement the full ARM
  dormant-to-SWD sequence rather than just the legacy JTAG-to-SWD switch.
- `pico-6retries-jlink.sr` — an early Pico run where 6 retries all fail cold-boot, then the J-Link
  connects. Same conclusion.
- `pico-last.sr`, `pico-wake.sr` — the first Pico-only wake-up that worked; `pico-wake.sr` is the
  clean capture where `IDCODE=0x6BA02477` comes back on the first attempt.

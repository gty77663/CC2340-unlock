# CC2340-ROM

Ghidra project for the CC2340R5 boot ROM.

## Contents

- `cc2340_rom.bin` — 12 KB boot ROM image (`0x0F000000`–`0x0F002FFF`), pulled from an
  unlocked dev board with `../saci-tools/dump_rom.jlink`.
- `fcfg.bin` — 1 KB factory config image (`0x4E000000`).
- `CC2340-ROM.gpr` + `CC2340-ROM.rep/` — Ghidra project files (open `.gpr` from Ghidra's
  project manager).
- `ghidra-scripts/` — helper scripts and TI header imports used during analysis.

## Opening the project on your machine

Ghidra stores the project owner's Linux username inside the project file and refuses to open
a project owned by someone else. Before you can open it, edit the OWNER value in
`CC2340-ROM.rep/project.prp` to match your username:

```xml
<STATE NAME="OWNER" TYPE="string" VALUE="your-username" />
```

Then open `CC2340-ROM.gpr` from Ghidra's project manager (File → Open Project).

## Reversing notes

The analysis of `SACI_process_command` (at `0x0F00156C`) and the authorized
`0x17 TOOLS_CLIENT` path leading to the FLBLCK write at `0x0F000C9A` is the
basis for the send-anchored glitch in `../writeup/BLOGPOST.md`. Cross-reference
with `../saci-tools/docs/DECOMPILATION.md`.

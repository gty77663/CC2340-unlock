# charapp

Small test firmwares and CCFG lock-state variants used to provision CC2340R5 bench parts into
known states for glitcher calibration and SACI/debug-lock characterization. Built with
CCStudio / SysConfig, targeting `LP-EM-CC2340R5`.

## Layout

```
charapp/
├── README.md           (this file)
└── charapp/            ← the CCStudio project itself
    ├── charapp.c
    ├── charapp.syscfg
    ├── CMakeLists.txt
    ├── lpf3_nortos.cmd
    ├── main_nortos.c
    ├── .ccs/           CCStudio project metadata
    ├── .vscode/        CCStudio launch + CMake settings
    └── artifacts/      pre-built firmwares and CCFG variants:
        ├── charapp.bin, charapp_hi.bin, charapp_min.bin, charapp_busy.bin
        ├── charapp.elf, charapp_hi.elf, charapp_min.elf
        ├── charapp.c, charapp_hi.c, charapp_min.c   (frozen source snapshots)
        ├── link.ld
        ├── ccfg_open.bin         (allowDebugPort=ALLOW, no lock)
        ├── ccfg_forbid.bin       (allowDebugPort=FORBID)
        ├── ccfg_both_forbid.bin  (both port and TOOLS_CLIENT forbidden)
        ├── ccfg_noapp.bin        (no valid app pointer — boot stops in ROM)
        └── ccfg_open_inf.bin     (ALLOW with "always allow" variant)
```

## How it's used

Provision a blank CC2340R5 bench part with a known lock state so the glitcher / probe scripts see
a predictable target. Typical flow via `saci-tools/`:

```bash
# Erase + flash a charapp binary + a chosen CCFG variant
python3 ../../saci-tools/saci_flash.py prov \
    charapp/artifacts/charapp.bin 0x00000000 \
    charapp/artifacts/ccfg_forbid.bin

# Then probe the resulting state from the host
python3 ../../saci-tools/saci_probe.py
```

The `charapp_busy` variant drives `DIO24` as a trigger output, used by the glitcher's `charapp`
calibration mode (`glitch_host.py --charapp …`).

## Opening in VS Code / CCStudio

**Open this folder (the outer `charapp/`) in VS Code:**

```bash
code <path-to-CC2340-unlock>/charapp
```

That's the single-folder workspace that works for both VS Code debug and CCStudio:

- **CCStudio** sees `charapp/` as its *container*: it is not itself a CCS project (no
  `.ccs/project.json` at this level), so `Workspace.getDefaultRoot()` picks it as the user-workspace
  root. CCStudio then discovers the project at `charapp/charapp/` and offers it in the project view.
- **VS Code debug** reads `charapp/.vscode/launch.json` at the workspace root — three configs that
  resolve their `cwd` / `executable` into `charapp/charapp/Debug/`.
- **CMake** is pointed at `charapp/charapp/` (via `charapp/.vscode/settings.json`), which is where
  `CMakeLists.txt` lives.

**Don't open `charapp/charapp/` directly** — it *is* a CCS project, so CCStudio's `getDefaultRoot`
check throws "User workspace must have at least one root-folder to serve as default project
container."

## Rebuilding

CCStudio generates the build output into `charapp/charapp/Debug/` (gitignored). If the build fails
with stale-path errors after the project has been moved or renamed, delete the whole `Debug/` tree
and let CCStudio reconfigure.

## Env vars for debugging

The launch configs in `charapp/.vscode/launch.json` reference two env vars so the paths stay
machine-neutral. Set them before launching VS Code — see the repo-root README's "Local setup"
section.

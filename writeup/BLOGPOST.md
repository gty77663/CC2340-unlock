# Reversing the CC2340 debug lock

I had a CC2340R5 in front of me with its debug lock set. The chip is a small Cortex-M0+ BLE part from TI with 512 KB of flash. SWD worked in the sense that a J-Link could connect and identify it, but every attempt to read memory failed. The lock was configured through two options in TI's SysConfig: one called "Allow Debug Port" and one called "Debug Authentication." I wanted to know, in detail, what those two options actually did inside the chip. So I pulled the boot ROM into Ghidra and started reading.

This is what I found and how.

## What I pulled

The boot ROM is 16 KB mapped at `0x0F000000`. On an unlocked CC2340 you can read that region straight through J-Link's AHB-AP, which is how I got my copy. The symbols TI left in the binary call the project Loki.

One thing worth noting up front: the boot ROM is not read-protected. On any unlocked dev board it's just there, readable through the standard AHB-AP without any special command, key, or sequence. TI's threat model treats the ROM as public — the security they're protecting isn't the algorithm, it's the per-chip configuration and the firmware the customer programs. A good decision, and it saved me the first hard step.

The first useful observation came before I had even finished naming the entry point. The very first instruction of `Boot_Main` writes a specific value into a register called `DBGSS.SPECIAL_AUTH_SET`. That write unconditionally enables two of the three debug APs behind the DP: `CFG-AP` and `SEC-AP`. There is no gate around it. Before that instruction runs the chip's APs are all off; after it runs, those two are on and stay on.

That is important because it means a probe can always talk to a CC2340, even one that is fully locked. SWD stays live, the SW-DP stays live, CFG-AP and SEC-AP come up with the first instruction of boot. The one AP that stays conditional is `AHB-AP`, the one a real debugger needs for memory access. The whole lock, every CCFG field and every layered gate, is about whether AHB-AP comes up at the end of boot or stays off.

That reframed the problem. A locked CC2340 is not an opaque brick. A probe can read status, identify the chip, and send commands through SEC-AP. It just can't read flash.

## Two configuration stores

Two blocks of configuration run the whole thing. FCFG at `0x4E000000` is factory-written and never changes. I was mostly interested in four 32-bit words at offset `0x3C0` that the ROM feeds into a function called `FCFG_ComputePermissionLevel`. That function takes the four words, XORs them with `0x41008002`, does some popcount arithmetic, and produces a device tier. Six tiers exist: LOCKED, PASSWORD-AUTH, ENGINEERING, FLASHLESS-TEST, TOOLS, and CUSTOMER. Every shipped customer part gets CUSTOMER.

The second block is CCFG at `0x4E020000`. Two fields matter for debug. One is a nibble inside the permissions word called `allowDebugPort`: `0xA` means allow, anything else means forbid. The other is a byte at offset `0x7D0` called `debugCfg.authorization`: `0x5A` means debug is OPEN, `0xA5` means a password is required and the SHA-256 hash lives at offset `0x7DC`, anything else means FORBID. Both fields sit inside CRC-covered regions, so there's no way to flip them with a soldering iron without also computing a valid CRC.

This is where the SysConfig checkboxes come from. `authorization` is the policy question — should debug be allowed at all? `allowDebugPort` is the hardware question — can the AHB-AP port even be enabled? Both have to be open for a probe to actually get in. Closing either one locks the chip.

## SACI, the channel that's always open

SEC-AP being always on means something practical: TI shipped a serial command protocol on it, and the boot ROM runs a dispatcher for that protocol. It's called SACI (Secure Access Communication Interface), and the dispatcher lives in a function called `SACI_ProcessCommand` that runs near the end of boot, before the application jumps. A probe talks to SACI by writing command words into four mailbox registers inside SEC-AP and reading responses back out.

SACI has around twenty commands. The useful ones: `NOP`, `GET_DIE_ID`, `GET_CCFG_USER_REC`, `REQ_PWD_ID` (reads the authorization byte), `SUBMIT_AUTH` (SHA-256-checks a submitted password), `VERIFY_MAIN` (CRC32 or blank-check a flash region), `PROG_MAIN` (write main flash), `PROG_CCFG` (write CCFG), `ERASE_CHIP`, `TOOLS_CLIENT` (promote to TOOLS tier), `RESET`, `EXIT_SACI_HALT`. The wire format and command list aren't a secret — TI ships a `cc23xx_dap_saci_util.gel` script with UniFlash that documents the protocol in plain text.

The interesting part is that each command has its own permission gate written into the dispatcher, and reading the dispatcher tells you exactly which parts of the chip's configuration each command touches. `GET_DIE_ID` has no gate — it just reads from FCFG. `REQ_PWD_ID` gates on CCFG validity and returns different things depending on the authorization byte. `VERIFY_MAIN` gates on a flag called `BootState[8]`, which is set from the CCFG `allowFlashVerify` nibble at boot. `PROG_MAIN` requires a magic key in word 1 plus a per-sector writability check. `TOOLS_CLIENT` gates on `BootState[0x0A]`, which comes from `allowToolsClientMode`.

That gate structure means SACI is a window into the chip's configuration. Each command either succeeds and tells you one bit about what the customer left open, or returns `0x86 NOT_ALLOWED` and tells you something else.

## Writing a prober

I wrote a small Python script to characterize a target chip through SACI. It's called `saci_probe.py`, about 400 lines of pylink and some helpers. The script attaches via J-Link in raw CoreSight mode — no high-level `jl.connect()` call, just DP and AP register reads and writes through pylink's `coresight_read` / `coresight_write` — selects SEC-AP, drives the mailbox registers directly, and parses the response words.

The sequence it runs:

1. `NOP` — sanity check the mailbox is alive.
2. `GET_DIE_ID` — identify the specific die. Returns 16 bytes of per-die data from FCFG. Useful as a fingerprint.
3. `REQ_PWD_ID` — reads the authorization byte. Four possible outcomes: `SUCCESS rwc=0` means the byte is `0x5A` OPEN; `SUCCESS rwc=2` (with two words of pwdId following) means `0xA5` PASSWORD; `NOT_ALLOWED` means anything else (FORBID); and a separate error path indicates CCFG CRC invalid.
4. `GET_CCFG_USER_REC` — dumps up to 128 bytes of the CCFG user record. Tells you what the customer stashed there, if anything.
5. `VERIFY_MAIN` blank-check on sector 0 — probes `allowFlashVerify`. `0x86` means verify is forbidden. `0x89 BLANK_CHECK` (not blank) means verify is allowed and sector 0 has data. `0x00` means verify is allowed and sector 0 is blank.
6. **Blank sweep** — if allowFlashVerify is open, loops the blank-check across all 256 main sectors and produces a bitmap of blank vs programmed. Two uses: finding a scratch sector for the dumper attack described later, and fingerprinting a firmware range by its CRC32s against candidate firmware images you've built yourself.
7. `PROG_MAIN` keyed probe — sends `PROG_MAIN` with the correct flash key and an all-`0xFF` payload at a known blank sector. NOR flash can't change state when written with 1s, so this is a true no-op at the cell level. The response code distinguishes a passed gate (`0x00` or `0x84`) from a closed one (`0x86`). Do **not** send this without the key — more on that in a moment.
8. `TOOLS_CLIENT` — if `allowToolsClientMode` is open, the chip promotes to TOOLS tier. This has to be the last probe, because TOOLS tier sandboxes subsequent flash operations: `VERIFY` or `PROG` after TOOLS_CLIENT just hang the mailbox with no response. Run anything flash-touching before TOOLS_CLIENT, not after.
9. `EXIT_SACI_HALT` — shut down cleanly (or skip and reset the chip if TOOLS_CLIENT took).

End-to-end runtime against a live chip is under two seconds. The output lists whether each CCFG permission is probably ALLOW, probably FORBID, or indeterminate. The indeterminate case usually hits `allowFlashProgram`, because `Flash_IsSectorWritable` consults the per-sector WEPRA bitmap first and if every sector is WEPRA-protected the global gate never gets to speak. That's a design feature of the chip, not a bug in the probe.

## The flash-key lesson

The probe script bricked a chip during development.

I noticed `PROG_MAIN` early. The handler calls through to `Flash_ProgramRegion`, and the dispatcher reads word 1 of the SACI request into a local variable called `data`. When I traced the handler I saw it zeroes those same request-buffer bytes at entry, and I assumed word 1 was reserved padding. It is not. The dispatcher captures the pre-zero value into `data` *before* the handler clears the buffer, and that captured value is passed into `Flash_ProgramRegion` as its first argument.

Inside `Flash_ProgramRegion`, that first argument is compared against a constant at `DAT_0f00225c`. If the comparison fails, the function has already unlocked the sector's WEPRA, loaded `CMDCTL`/`CMDTAR`/`CMDDAT` with the write parameters, and primed the flash FSM. The fail path returns with a cleanup write that triggers a tamper erase. Wrong value in word 1 wipes the chip.

The constant is `0xB7E3A08F`. It lives in plain text inside TI's `libFlashCC23xx.so` inside UniFlash. If I had read their client library before writing mine, I would have seen it.

I was a day into blaming everything else — the reset write to SEC-AP RSTCTL, a hypothetical tamper response to repeated probes, the sequence in which I was arming the mailbox — before I went back and actually traced `Flash_ProgramRegion` end to end. That constant now lives in a feedback note so I don't make the same mistake again. The probe script sends it on every `PROG_MAIN`, and there's an assert that fails loudly if someone edits the constant out.

## What writing flash actually does

Two things about flash writes that I had to learn by breaking them.

First: NOR cells can only go 1→0. Program clears bits that are already 1; erase is the only way to set them back. "Writing" a flash word is really ANDing it against whatever's already there. If you want to change a stored value to one that needs new 1 bits, you can't. Partial-word programming works by the same rule — you can patch bytes in a programmed sector, but only bits that were already 1.

Second: ECC. Each 128-bit main flash word has extra bits behind it that encode an error-correcting code over the data. On read, the flash controller recomputes ECC from the data bits and compares. One flipped bit gets corrected silently. Two or more flipped bits raise a bus fault. That's what keeps ten-year retention honest, and it's what makes CC2340 code fail-stop instead of silently consuming bad flash data.

Those two combine in an annoying way. When `PROG_MAIN` runs, the controller writes your data bytes AND the ECC it computes for your data. On a blank cell, writing 0xFF is fine — data stays 0xFF, the ECC bits settle to ECC(0xFF), everything self-consistent. On a cell that already holds `X ≠ 0xFF`, writing 0xFF turns into: data AND 0xFF = X (no change), ECC AND ECC(0xFF) = garbage that doesn't match the ECC of X. The bytes read back correct. The ECC doesn't. Next time the CPU fetches that word, bus fault.

The probe script's `PROG_MAIN` keyed check felt safe in the abstract — "it's all 1s, NOR cells can't change, no-op." That's half right. True no-op on a blank sector. Silent corruption on a programmed one. I added a `--prog-blank-only` flag that restricts it to sectors the sweep marked blank, which is what you want on any part you care about.

The same constraint kills a whole family of "surgical CCFG edit" ideas. You can't flip one nibble in a programmed CCFG by rewriting that word, because `PROG_CCFG_SECTOR` only accepts a fully blank target — TI's spec says "All bytes in the CCFG sector must be 0xFF before the CCFG sector programming begins (a chip erase must have happened before)." No patching `allowDebugPort`. No retargeting `pAppVtor`. If you want a different CCFG, you erase the chip, which erases the firmware you were trying to extract.

## Six enable sites

I searched the ROM for calls to `DbgSS_EnableDebugAP`, the function that writes the `AHBAPEN = 1` bit. There are six of them.

The first fires early, if FCFG decodes to a factory tier. The second fires after SACI's tools-client or flashless-test mode has run and boot has resumed. The third fires on the custom-bootloader launch path. The fourth fires on the normal app launch. The fifth fires inside the SACI password-submit handler after SHA-256 of the submitted password matches the stored hash. The sixth fires inside SACI command `0x12` after a different SHA-256 comparison against a secret that lives in the ROM itself — TI's own factory-recovery key, which I have not extracted.

For each site I traced the exact chain of conditions above it. Sites 5 and 6 are hash-protected, so they are off the table for fault injection. Site 1 needs a die-level tier that customer parts cannot have. The three sites that matter if you want AHB-AP on a customer part are 2, 3, and 4.

## The kill switch

Even when one of those sites turns AHB-AP on, a separate write can undo it. A specific 32-bit value written to `DBGSS.SPECIAL_AUTH_SET` tells the Debug Subsystem to master AHB-AP off at the bus level. Once it's set, nothing software does brings AHB-AP back up until the next cold reset. The ROM calls that value DBGDIS.

The ROM writes DBGDIS in exactly two places. One is driven by FCFG and only fires on factory dice. The other is driven by CCFG — specifically, if `allowDebugPort` is anything other than `0xA`, boot writes DBGDIS during `Boot_ApplyCCFG_FlashProt_Debug`, the function that applies customer configuration right before the app jump.

I pulled up the disassembly around that write. It's one `cmp` of the nibble against `0xA`, one `beq` to skip, and one `str` that writes DBGDIS to the register. Three instructions. No shadow comparison. No anti-fault doubling. No redundancy.

Everything else in the system is doubled. The debug-authorized flag is read twice before it's used. Tier checks are called twice. Even the flash-programming key check verifies a shadow value and trips a tamper response if they disagree. Not this one write. Three instructions guard the single decision that makes a customer-forbidden configuration useful as a lock.

## The two instructions that matter

If a customer locks both `authorization` and `allowDebugPort`, the chip boots into the app with `BootState[0x10] = 0xA2` (not authorized) and with DBGDIS armed. Both have to be reversed to open AHB-AP on the app path. Two separate instructions, two separate glitch events.

**Instruction one: the DBGDIS `str` at `0f00107a`.**

```
0f00106e   ldr   r0,[r4,#0x18]       ; r0 = CCFG+0x18 permissions word
0f001070   lsrs  r0,r0,#0x1c         ; r0 >>= 28 → allowDebugPort nibble
0f001072   cmp   r0,#0xa             ; nibble == ALLOW?
0f001074   beq   0x0f00107c          ; if ALLOW, skip DBGDIS
0f001076   ldr   r0,[0x0f001354]     ; r0 = DBGDIS value
0f001078   ldr   r1,[0x0f001358]     ; r1 = DBGSS.SPECIAL_AUTH ptr
0f00107a   str   r0,[r1,#0x4]        ; ← WRITE DBGDIS
0f00107c   ldr   r6,[0x0f001234]     ; fall-through
```

One `str`. Undoubled. A single-instruction glitch that skips the store prevents DBGDIS from ever being armed. Equivalently, faulting the `beq` at `0f001074` to take the branch when the nibble isn't `0xA` has the same effect. Either way, one glitch disables the hardware kill switch for the rest of this boot.

**Instruction pair two: the `bne`s at `0f001082` and `0f001092`.**

```
0f00107e   ldr   r0,[r6,#0x10]       ; BootState[0x10]
0f001080   cmp   r0,#0x55            ; authorized?
0f001082   bne   0x0f0010a2          ; ← skip Site 4
0f001084   movs  r0,#0x20
0f001086   bl    IsDevTier           ; customer tier? passes naturally
0f00108a   cmp   r0,#0x0
0f00108c   beq   0x0f0010a2
0f00108e   ldr   r0,[r6,#0x10]       ; BootState[0x10] again (anti-FI)
0f001090   cmp   r0,#0x55
0f001092   bne   0x0f0010a2          ; ← skip Site 4 (second check)
0f001094   movs  r0,#0x20
0f001096   bl    IsDevTier
0f00109a   cmp   r0,#0x0
0f00109c   beq   0x0f0010a2
0f00109e   bl    DbgSS_EnableDebugAP ; SITE 4 fires
```

These two `bne`s are the anti-FI doubled check on `BootState[0x10] == 0x55`. On a locked part the value is `0xA2`, so both fire and Site 4 is skipped. Both have to fall through for Site 4 to execute. They sit about 15 cycles apart, so one wide glitch can sometimes cover both; more reliably, two short pulses target each individually. The two `IsDevTier` calls between and after return `1` on customer tier naturally, so they don't need faulting.

An alternative upstream target — the authorization check at `0f000aa0`/`0f000aae` that would set `BootState[0x10]=0x55` directly — is also doubled with the same geometry, but has two disadvantages. The two `bne`s there form a chain (the second check only runs if the first `bne` fell through), so a missed first glitch wastes the second window. And they fire about a hundred instructions earlier in boot, leaving a long window where something could overwrite the value you just placed. Site 4's `bne` pair are independent, more forgiving, and immediately followed by the enable call.

Put together: three instruction locations, two glitch events (because the Site 4 pair can often be covered by a single wider pulse). The DBGDIS `str` is the most important target in the entire ROM.

## Three attack ideas

### Path 1: glitch the app path

Described above. Rig is standard CC-series fault injection: a Pi Pico with a MOSFET crowbar on VDD, triggered off reset release. The hard part is finding the window. Boot takes a few hundred microseconds and `Boot_ApplyCCFG` sits after a flash-trim loop whose duration depends on the trim values, so the window moves slightly from part to part. In practice you either use a side-channel trigger — nothing is more reliable than a correlation on power rail transients during the trim loop — or scan the whole boot phase.

### Path 2: glitch TOOLS mode

Sideways. SACI command `0x17 TOOLS_CLIENT` promotes the chip into TOOLS tier if `allowToolsClientMode` is open. If it isn't, the handler's gate is a single byte compare against a flag computed from a single CCFG nibble read at boot. Glitch that compare, the handler proceeds as if the nibble were open, the chip ends up in TOOLS tier, and boot takes the Site-2 path to AHB-AP. Different instruction and timing window than the DBGDIS glitch, so it's an alternative target if the first one turns out to be noisy.

### Path 3: write a dumper

No glitcher required if `allowFlashProgram` is open. Call `PROG_MAIN` from SACI with the real key and an attacker-authored payload into any blank sector. Write a small Thumb stub that reads the vector table, finds the real reset vector, and bit-bangs the whole 512 KB of flash out of a GPIO pin as UART. Hijack a vector to get the stub executed — either reprogram `pAppVtor` if `allowChipErase` is also open, or overwrite a timer-interrupt vector in the app's own vector table if it isn't. Most firmware services at least one periodic interrupt. Reset. A logic analyzer on the chosen GPIO captures the whole flash in under a second of real toggle time. No glitch, no secret, no chip erase.

## No fixed table at zero

A detour on vector tables, because I had to work this out before Path 3 and the schedule-a-jump ideas it suggests.

The CC2340 has no fixed vector table at flash `0x00000000`. People who write ARM assume there is one because most Cortex-M examples look that way. On this part the CPU's reset fetch goes to the boot ROM at `0x0F000000`, not flash.

Mechanically: Cortex-M0+ keeps the active vector table base in an MMIO register called VTOR (`SCB->VTOR` at `0xE000ED08`). At power-on the memory map hands the reset fetch to the boot ROM, so vector[0] (initial SP) and vector[1] (reset handler) come from ROM. Boot_Main does its thing, and at hand-off it sets `VTOR = pAppVtor` and jumps to `pAppVtor[1]` with SP loaded from `pAppVtor[0]`. Every exception the CPU takes after that vectors through the table at `pAppVtor`.

Where `pAppVtor` points is whatever the vendor's linker chose. Many apps link at `0x00000000` so the vector table does sit at the start of flash — but only because the linker put it there, not because the hardware demanded it. An OTA-dual-slot app has one table at `0x00001000`, another at `0x00040000`, and the user bootloader rewrites `pAppVtor` to pick which is current. The CCFG field is the one knob that connects "where in flash" to "what the CPU uses."

This is why Path 3 said "overwrite a timer-interrupt vector in the app's own vector table." Hijacking execution has to hook into the vector table that `pAppVtor` identifies, and we don't know where that is without reading CCFG, which we can't do in bulk. The practical way to find it is to run the chip briefly and watch which flash addresses it touches after boot, or, if `allowFlashVerify` is open, use `VERIFY_MAIN`'s CRC32 oracle to fingerprint candidate layouts sector by sector.

The "schedule a jump from outside" idea doesn't work either, and this took me a while to accept. With AHB-AP open in TOOLS mode, it's tempting to think you can write a new value into VTOR, trigger an exception, and let the CPU fetch vectors from the address you chose. It fails because TOOLS mode isolates flash at the bus level before AHB-AP comes up. The vector fetch goes through the same gate as every other flash read, hits nothing, faults. The HardFault vector fetch faults for the same reason. The CPU locks up. The flash-isolate register, FLBLCK, is sticky — once the bit latches during TOOLS entry it stays latched until the next cold reset, and a cold reset wipes everything else you set up.

So the vector table is "ignored by hardware unless CCFG says to use it." Execution lands in flash only where CCFG's two pointers say, and nowhere else, until CCFG changes, which takes an erase, which defeats the attack. The redirect question collapses back to Path 1 and Path 2 — glitching the boot ROM — which is why those are the attacks worth a rig.

## Path 2, up close

The brief description above says "glitch the compare." That's one version of Path 2, for a chip with `allowToolsClientMode = FORBID`. The second EDG5 I got my hands on had it set to ALLOW, which looks easier at first — no glitch needed to enter TOOLS mode — and turns out to not be, because entering TOOLS mode the legitimate way also locks flash off the bus.

Reading the rest of `SACI_ProcessCommand` showed how TI wired it. `TOOLS_CLIENT` doesn't put the chip into TOOLS mode directly. It writes a one-byte breadcrumb — `0x55` at SRAM address `0x20000444` — sets two exit flags, and returns. Boot_Main picks the breadcrumb up right after SACI returns:

```
0f000c80  ldr   r7,[status_base]
0f000c84  str   0x37,[r7+0x28]       ; "entering TOOLS" marker
0f000c8a  bl    MemZero(sram, 48)
0f000c8e  ldr   r0,[r4,#0x14]        ; read 0x20000444
0f000c90  cmp   r0,#0x55
0f000c92  bne   0x0f000cbc           ; redundant check 1
0f000c94  ldr   r0,[r4,#0x14]        ; re-read
0f000c96  cmp   r0,#0x55
0f000c98  bne   0x0f000cbc           ; redundant check 2
0f000c9a  ldr   r4,[&VIMS_FLBLCK]    ; load &FLBLCK → r4
0f000c9c  str   r6,[r4,#0x0]         ; FLBLCK = 1  (lock)
0f000c9e  movs  r0,#0x8
0f000ca0  bl    0x0f0010ea           ; permission check
0f000ca4  cmp   r0,#0x0
0f000ca6  beq   0x0f000cac
0f000ca8  bl    0x0f000fa2           ; conditional
0f000cac  bl    0x0f002f6c           ; TOOLS mainloop
0f000cb0  str   r6,[r4,#0x0]         ; FLBLCK = 1  (lock again)
0f000cb2  movs  r0,#0x38
0f000cb4  str   r0,[r7,#0x28]
0f000cb6  b     0x0f000cb6           ; park CPU
```

Two `str r6, [r4, #0x0]` writes bracketing the TOOLS mainloop. Both set FLBLCK, the bit that gates flash off the system bus. FLBLCK is sticky — once set, only a cold reset clears it, and a cold reset wipes everything else we set up. If both writes land, TOOLS runs with flash walled off, which is the intended design: the host drives TOOLS from outside, no code needs to execute from flash. The two writes are TI's belt-and-braces. Skip one with a glitch and the other still fires.

But both writes use the same `r4`. And `r4` is loaded exactly once, at `0f000c9a`.

That LDR is where both writes share their setup. Corrupt the load — register corruption or instruction skip — and `r4` ends up pointing at something that isn't `&FLBLCK`. Both subsequent stores at `0f000c9c` and `0f000cb0` write into garbage. The ARM procedure call standard says `r4-r11` are callee-saved, so the three BLs between the two stores preserve whatever bad value we put in `r4`. One glitch invalidates both stores.

What the attack buys: FLBLCK stays 0, the TOOLS mainloop runs against a flash bus that isn't isolated, and the SACI flash-touching commands this chip already permits at the CCFG level — `VERIFY_MAIN`, and with the right conditions `PROG_MAIN` — go through normally. The CPU parks at `0f000cb6` afterward, which is fine. We don't need code execution. We need the TOOLS mailbox serviced while the flash bus stays visible.

### A compiler subtlety

Both stores survive compilation — `FLBLCK` is volatile MMIO, and the C standard forbids eliding or merging volatile writes. What the compiler gets to decide is how `&FLBLCK` reaches each store. AAPCS says `r4-r11` are callee-saved across function calls, so the register allocator sees a loop-invariant address, parks it in a callee-saved register, and the three intervening BLs preserve it by convention. One address load, two stores. Textbook common-subexpression elimination, and against the threat this bracketing pattern typically defends — an SEU that flips `FLBLCK` back to 0 mid-session — the merge doesn't weaken anything. Two writes temporally bracketing the mainloop still catch a bit flip and re-lock the bus. The redundancy that matters there lives in the time domain.

What changes is the FI picture. Source-level "two independent writes to the same volatile" reads one way to an SEU threat model and a different way to a deliberate-glitch threat model. SEU resistance needs two temporally separated stores. Glitch resistance needs two independently computed stores — two LDRs and two STRs — because an attacker can corrupt shared setup instead of corrupting the writes themselves. Standard C doesn't distinguish between those two readings. Nothing in `volatile`, in memory barriers, or in any pragma I know of forces the compiler to emit a separate address load per use. Getting it takes inline asm with explicit register clobbers on each write, or splitting the writes into separate non-inlinable functions whose shared setup can't be hoisted. Neither is idiomatic, and both impose a cost everywhere they're applied.

Worth remembering as a general shape. Anywhere compiler-emitted ARM assembly shows two redundant volatile writes bracketing a protected region, check whether the two operands share a base register. If they do, one upstream LDR collapses the redundancy, and that LDR is where the attack goes.

### Finding the timing anchor

Glitching the LDR means firing a ~2-cycle pulse at the right moment during boot. "The right moment" needs a stopwatch, and the stopwatch needs an anchor the Pico can observe over SWD.

Two obvious choices. The host SWD write of the `0x17` opcode — call that anchor A. Or the host SWD read of the `0x17` response word — anchor B. I picked B.

Anchor A has one segment that can't be dead-reckoned: SACI's idle polling loop sits waiting on the mailbox, and my write lands whenever it lands — the ROM only sees it on the next poll. Each idle iteration is roughly 20 cycles (two LDRs, a bit test, a branch, loop back), so the jitter is bounded at ~20 cycles. That's an order of magnitude wider than the LDR's 2-cycle target window. Anchor A means stepping through delays to find the hit rather than landing first try.

Anchor B moves the clock past the jitter. By the time the host can read the response word, three things are already true: the mailbox saw the command, the case `0x17` body ran all the way through (including the 128-byte MemCopy that stages the TOOLS data region in SRAM), and the TX drain posted the response. From that read forward, every step is static:

```
host reads response word from DBGSS_TXD+8      ← trigger
  clear processing flags                       ~10 cyc
  loop back to top of SACI mainloop             ~3 cyc
  exit-flags check fires true                   ~7 cyc
  SysTick disable (two stores)                  ~6 cyc
  POP/BX from SACI_ProcessCommand               ~5 cyc
  fall through to Boot_Main @ 0x0f000c80
    ldr r7,[status_base]                        2 cyc
    movs 0x37                                   1
    str 0x37,[status+0x28]                      2
    movs 48                                     1
    ldr r0,[memzero_dst]                        2
    bl MemZero(48-byte SRAM)                    297  ← 48-iter STRB loop dominates
    ldr [r4+0x14]                               2
    cmp #0x55                                   1
    bne not taken                               1
    ldr [r4+0x14]                               2
    cmp #0x55                                   1
    bne not taken                               1
  ────────────────────────────────────────────────
  ≈ 344 cyc from response read to LDR fires
```

At 48 MHz that's 7.2 µs. Cortex-M0+ has no cache, no interrupts fire during ROM boot, and MemZero runs from ROM so there's no flash prefetch variance. The span is deterministic to the cycle.

In Pico-wavetable units — one sample every 4 ns at 250 MHz sys clock — that's **about 1790 samples** between the SACI-response-read edge and the LDR fetch. The LDR itself is a 2-cycle M0+ instruction (~10 Pico samples wide), so widths in the 4–12 sample range are what the characterisation sweep (next section) identified as the single-instruction-skip zone. 1790 is the centre of the offset sweep; a hundred-sample band either side absorbs pin propagation and residual SWD-transition slop.

The 297-cycle MemZero is 86% of the budget — a tight, flat STRB-loop current signature that's also useful for shoot-the-pulse verification on an oscilloscope.

### Characterising the rig with charapp

The 1790-sample offset and the 4–12 sample width guidance didn't come from theory. They came from running a few thousand glitches at a second unlocked CC2340 that was flashed with a tiny purpose-built program I'll call charapp (its full name is `empty_LP_EM_CC2340R5` + my `mainThread` port of `charapp.c`, but nobody needs that mouthful). The idea: before pointing the rig at the locked target, prove the rig can do what it has to do, and measure the specific pulse widths that produce single-instruction effects. If the rig can't cleanly skip one `adds` in a tight loop on an unlocked chip, it certainly can't cleanly skip one LDR in the ROM on the locked one.

Charapp is about 60 lines of C. It owns one GPIO (`DIO24`, wired to Pico `GP10`), initialises a 5-word result block at `0x20001000`, and then spins forever in this body:

```c
for (;;) {
    volatile uint32_t i;
    uint32_t cnt = 0;

    GPIO_DOUTSET = TRIGGER_MASK;        // DIO24 goes high — trigger edge
    for (i = 0; i < LOOP_N; i++) cnt++; // 5000 iterations, volatile i
    GPIO_DOUTCLR = TRIGGER_MASK;        // DIO24 goes low — loop done

    RESULT = cnt;                       // observable outcome
    DONE   = 0xC0FFEE;                  // "the loop finished and we got here"
    RUNS   = RUNS + 1u;                 // counter of completed iterations
    short_delay(10000000);              // ~2 s pause for host readout
}
```

`i` is declared `volatile` on purpose: that forces a real load/store every iteration instead of letting the compiler strength-reduce the loop into a single `cnt = LOOP_N;` assignment. The compiled loop body is roughly four M0+ instructions — a tight, cycle-counted target that mirrors the kind of two-to-three-cycle flow the LDR at `0x0f000c9a` sits inside. Same clock, same ISA, same prefetch behaviour.

The Pico watches `DIO24` on `GP10`. Rising edge → trigger. It fires the glitch wavetable at some sample offset into the loop with some pulse width, waits for the falling edge (counter done, `RESULT` written), halts the chip over AHB-AP (unlocked: it comes up normally), reads all five result words, and classifies the shot. Then it releases the chip, POR's it, and goes again at the next (offset, width) cell.

Classification is the interesting part. On a clean run, `RESULT == LOOP_N = 5000`, `DONE == 0xC0FFEE`, `RUNS == 1` (just the one iteration completed since POR). Anything else tells you something about what the glitch did. The buckets:

| Outcome | Rule | What it means |
|-|-|-|
| `NORMAL` | `RESULT == 5000`, `DONE == 0xC0FFEE` | No glitch effect; pulse missed every live instruction. |
| **`SKIP_1`** | `|RESULT − 5000| ≤ 3`, `DONE == 0xC0FFEE` | **Clean single-instruction skip** — one or two `adds r1, #1` got dropped on one or two iterations. This is the calibration signal. |
| `SKIP_FEW` | `|RESULT − 5000| ≤ 50` | Several instructions skipped; still finished the loop. |
| `SKIP_MANY` | `|RESULT − 5000| ≤ 5000` | Loop-level damage — exited early, control flow hiccup. |
| `CORRUPT` | `|RESULT − 5000| > 5000` | Register file got a wild value — `cnt` ended up as `0x6E5A3C00` or similar nonsense. |
| `WEDGE` | Trigger stayed high past timeout | Iterator `i` corrupted so the loop condition never trips. CPU stuck. |
| `CRASH` | `DONE != 0xC0FFEE` | Loop finished but something broke before the status write — HardFault, BusFault, etc. |

`SKIP_1` is the only bucket that matters for Path 2. The locked-chip attack needs to drop exactly one LDR; we don't want corrupted registers, we don't want WEDGE, and we especially don't want "the loop completed but with garbage." The width that maximises `SKIP_1` while minimising everything else is the width to use on the real target.

The sweep that produced the Path-2 guidance was 32 offsets × 25 widths × 100 repeats per cell — 80,000 shots, about 90 minutes of wall-clock. The host script tallies per-offset and per-width outcome counts and prints a top-5 table sorted by `SKIP_1` count. The width ranking came back with two tight clusters: one at 4 samples (16 ns), another at 20–22 samples (80–88 ns). The narrow cluster is clean single-adds skip; the wide cluster lands in the "adds plus the next instruction" pair — still often SKIP_1 by the delta rule, but with more WEDGE in the same cell. The narrow cluster is what the single-instruction-skip calibration argues for.

Translating that to the LDR at `0x0f000c9a`: same chip clock, same instruction cycle time, so the pulse width that cleanly skips one `adds` on charapp is the pulse width that cleanly skips one LDR on the locked part. The 4–12 sample band I quote in the timing anchor section is the charapp 4-sample cluster plus a margin to either side.

The offset side of the calibration works a bit differently. On charapp, the Pico has the DIO24 edge as a hardware-synchronous trigger with ns-scale accuracy, so the offset sweep just measures "where in the loop is this width maximally effective." That's not transferable — Path 2's offset depends on where the LDR sits inside the SACI tail, not where `adds` sits inside a counter loop. The 1790-sample offset is dead-reckoned from the ROM disassembly, as laid out in the previous section. Charapp proved the pulse *can* cleanly skip one M0+ instruction at this chip's clock speed; the ROM analysis says *which* one.

Two other results from the sweep worth keeping in mind:

- **Reproducibility matters more than peak HIT rate.** Top-ranked cells in a 1-shot-per-cell sweep were often noise — cells that hit once and never again. In the 100-shot-per-cell version, cells with 10–20 reproducible hits were way more interesting than cells with one apparent "huge" hit. The host script's `--repeats` flag and the summary table's tiebreak-by-total-effective-events logic exist specifically to catch this.
- **The counter-loop model is pessimistic for the LDR.** The `adds r1, #1` is a one-cycle instruction; the LDR at `0x0f000c9a` is two cycles. A wider pulse window still covers a two-cycle instruction even if it slightly misses the one-cycle one. So if the real Path-2 attack ends up needing wider pulses than the 4-sample charapp cluster suggests, that's not a failure — it's just the LDR being more forgiving than the `adds`.

The sweep also produced the `--repeats` argument against single-shot sweeps generally. A cell showing 1 HIT out of 100 shots is below the noise floor; a cell showing 15/100 is a real zone. Nothing in the single-shot ranking tells you which is which. For a 2100-shot Path-2 sweep at 20 repeats per cell (the one in the next section), the same logic applies: don't trust a cell until it has at least 3–4 HITs out of its 20 attempts.

### Why the Pico had to drive SWD itself

The 1790-sample offset only buys you anything if the Pico can observe the trigger event — the moment the SACI 0x17 response word comes back — with similar precision. During charapp calibration the J-Link drives SWD and the host times the glitch over USB. That works when the trigger is the target's own DIO24 pin. For Path 2 the trigger lives inside the SWD mailbox transaction, and the path from "ACK pulse on SWDIO" to "pylink's `coresight_read` returns in Python" runs through the J-Link's USB stack, the SEGGER DLL, the kernel scheduler, and the Python runtime. End-to-end that's milliseconds of jitter, three orders of magnitude wider than the LDR's ~10-sample window.

So the Pico has to own both ends of the shot — the glitch rail and SWD. Then the response-read ACK edge and the glitch-pulse edge both come off the same 250 MHz counter and the delay between them is static to one Pico cycle.

### What it took to make Pico-driven SWD talk to this chip

The textbook SWD bring-up sequence — 56 cycles of SWDIO high, 16 bits of `0xE79E` (JTAG-to-SWD switch), line reset again, 16 idle zeros, DP IDCODE read — is what every tutorial shows and what my first implementation did. It didn't work on the CC2340R5. The ACK bits came back as `(1,1,1)` — a value that isn't in the ADIv5 spec; it's what you read when the target never drives SWDIO and Pico's internal pull-up fills in ones. The same bit pattern from a J-Link into the same pins on the same chip read `IDCODE=6BA02477` on its retry.

The TRM explains it if you read §5.3.1 carefully: *"the SWD interface is enabled during the boot process"* (not at POR release) and *"an invalid sequence doesn't wake the device from shutdown mode."* The CC2340R5's SW-DP comes out of cold reset in the **ARM dormant state**, introduced in ADIv5.2. A dormant DP ignores the legacy `0xE79E` switch entirely. It's listening for one specific wake-up sequence and nothing else.

That sequence, as decoded from a J-Link capture and cross-checked against ARM IHI 0074 §B5.3.3 (every value LSB-first on the wire):

1. ≥50 cycles SWDIO high (J-Link sends 62; I send 62).
2. The 31-bit JTAG-to-dormant transition `0x33BBBBBA` — 31 bits, not 32.
3. 8 cycles SWDIO high.
4. The 128-bit selection alert `0x19BC0EA2_E3DDAFE9_86852D95_6209F392`, transmitted **low 32-bit word first**: `0x6209F392`, `0x86852D95`, `0xE3DDAFE9`, `0x19BC0EA2`.
5. 4 cycles SWDIO low.
6. 8-bit SW-DP activation code `0x1A`. (`0x0A` selects JTAG-DP; `0x1A` selects SW-DP.)
7. ≥50 cycles SWDIO high (line reset; J-Link sends 56).
8. ≥2 cycles SWDIO low (idle; J-Link sends 16).

The one load-bearing detail that isn't obvious from the sequence alone: after the wake-up, the first DP transaction must be a DP IDCODE read. ABORT or CTRL/STAT writes beforehand leave the DP in a state where every subsequent transaction FAULTs and the only way out is another full wake-up. The ADIv5 spec says this in one sentence in §B5.2.2 and the chip is silent about it when you get it wrong.

With the wake-up emitted and IDCODE read first, the Pico reads the DP on the first attempt after a cold POR. ABORT clear, CTRL/STAT powerup polling for `CDBGPWRUPACK | CSYSPWRUPACK`, and SACI mailbox transactions all work from there, byte-for-byte identical to what `saci_probe.py` does over J-Link. The only difference is where the stopwatch starts — on SWDIO, measured in Pico cycles, which is what Path 2 needs.

Two things worth remembering for anyone rolling an RP2040 SWD driver against a modern ARM part:

- **ADIv5.2 and ADIv6 targets may start in dormant.** This is a spec change, not a vendor quirk. If your SWD code works on one chip family and silently fails on another, dormant is the first thing to check.
- **IDCODE-first after any line reset or wake-up.** Not optional. Writing ABORT or CTRL/STAT before IDCODE locks the DP for the rest of the session with no diagnostic from the target.

### The receive anchor didn't survive the bench

Everything above picked anchor B — the response read — and dead-reckoned ~1790 samples from it. On paper it's the right call: from the response read forward, the ROM path is static. The problem is the word *read*. Anchor B assumes the Pico knows the instant the response word lands. It doesn't. The ROM writes the response to the mailbox on its own clock; the Pico finds out by *polling* the SEC-AP RXCTL ready bit over SWD. And one poll is a whole AP read — a posted read plus the RDBUFF read, ~92 SWD clocks. Even at a 25 MHz PIO SWD clock that's ~3.7 µs per poll, and the ready bit can flip high anywhere inside that window. So the "anchor" the Pico actually gets is quantised to one SWD transaction — call it ~900 Pico samples of jitter sitting on a target window of ~10. The response edge is static relative to the LDR; our *detection* of it is not. Pico-driving SWD removed the millisecond USB jitter, but it can't remove the one-transaction poll quantisation, because you can't read a status bit in less than a transaction.

Two large sweeps anchored on the response returned zero hits — exactly what ~900 samples of jitter on a 10-sample window predicts.

The fix is to stop reading and start *writing*. Anchor on the host's own `0x17` send — the last SWD clock edge of the TXD write. That edge is unconditional: the Pico emits it, so it's known to one Pico cycle, no poll, no quantisation. The cost is that the offset grows — it now has to span the entire `0x17` handler (the 128-byte MemCopy, the permission-word write, the gate store) that anchor B got to skip — but longer-and-static beats shorter-and-jittery every time. The only residual uncertainty is the ROM's own receive poll: after the Pico's edge, the SACI mainloop notices the new command on its next ~24-cycle iteration. That 24-cycle window — 500 ns, ~125 Pico samples — is the irreducible jitter floor, and it lives inside the target where no amount of host cleverness can reach it. It's the same ~20-cycle idle loop I'd flagged as anchor A's weakness; send-anchoring doesn't dodge it, it just makes it the *only* uncertainty instead of one of several.

### Letting the disassembler count the cycles

Send-anchoring means the offset is no longer ~344 cycles of SACI tail — it's the whole path from the ROM consuming the command word to the LDR, handler included. Hand-counting that across the dispatcher, a 128-byte MemCopy, a permission-word helper with nested popcount/clz calls, the mailbox response ship, the function epilogue, and a 48-byte bzero back in the caller is exactly the kind of tedious, error-prone bookkeeping that's easy to get wrong by the fifty cycles that matter.

So I had an LLM agent do it, driving Ghidra over MCP. Point it at `SACI_ProcessCommand` and the caller, hand it the Cortex-M0+ timing rules (ALU 1 cycle, load/store 2, taken branch 3, `bl` 4, `pop {…,pc}` 1+N+2), and have it walk every basic block on the authorised path and sum the cycles — disassembling each callee to cost it, and flagging anything data-dependent. It came back with **854 cycles** from command-consume to the LDR, and — the part that actually matters — a proof that the number is *fixed*: the only data-dependent branches on the path are the fatal-halt exits the ROM takes when a permission check fails, and a trace that reaches the LDR by definition never takes them. No range, one number. It measured the 24-cycle receive-poll period (the jitter floor above) in the same pass, as a by-product of locating the consume point.

854 cycles at 48 MHz is 17.8 µs, which at 4 ns per Pico sample is **4448 samples**. The first bench sweep centred there hit at **4480 samples** — 32 samples, 128 ns, off a cold static prediction spanning 854 cycles of ROM with no bench feedback in the loop. Cycle-exact ROM timing is a job worth handing to something that doesn't get bored on instruction 600 of 854, as long as you make it *show* the per-block arithmetic so you can spot-check the callees it costed.

### Why 48 MHz and 4 ns is enough

The reason any of this is tractable is a resolution mismatch in the attacker's favour. The target is a Cortex-M0+ at 48 MHz: one clock is 20.8 ns, and the LDR at `0x0f000c9a` is a 2-cycle instruction, so the window you have to land a pulse in is about 42 ns wide. The Pico's glitch wavetable clocks at 250 MHz — one sample every 4 ns. That's ~5 Pico samples per target clock, ~10 samples across the 2-cycle LDR. You get to place *and* size the pulse with five times the time resolution of the thing you're attacking. A single-cycle instruction would be ~5 samples wide — still resolvable; the 2-cycle LDR is just more forgiving, which is part of why it's the chosen target.

The flip side is that the Pico's resolution was never the bottleneck. When the pulse is five samples wide and the aiming jitter upstream is a hundred and twenty-five, you're not width-limited, you're anchor-limited — and the limit is a target-side constant (that 24-cycle receive poll), not anything on the rig. It caps the per-shot hit rate at roughly window-over-jitter, ≈ 42 ns / 500 ns ≈ 8%. The characterisation sweep around the winning cell bore that out: a flat ~2–6% plateau smeared across a ~120 ns offset band, no sharp peak, every cell firing but only a handful opening. That's not a tuning failure — it's the dither drawing the target window for you, once per 20-odd shots. And a single open dumps all of flash, so an 8%-ceiling attack with free retries is, operationally, a solved one.

## What SysConfig doesn't let you turn off

SysConfig v1.29 is how TI expects customers to generate CCFG for a CC2340, and it doesn't expose a checkbox for `allowToolsClientMode` — the CCFG nibble that gates the entire TOOLS-mode entry chain. The Device Permission Settings it does expose:

![SysConfig Device Permission Settings](sysconfig-ccfg.png)

Five permission checkboxes. "Allow SWD Debug Port" maps to `allowDebugPort`. "Allow Flash Verify", "Allow Flash Program", and "Allow Chip Erase" map to the obvious CCFG nibbles. "Allow Return To Factory" maps to a separate code path (`allowReturnToFactory`), not TOOLS. The dropdown underneath selects the `authorization` byte — OPEN, PASSWORD, or FORBID. There's no "Allow TOOLS Client Mode" checkbox.

The `allowToolsClientMode` nibble still exists in the CCFG field it has always had, and it's still a settable member of the generated SysConfig output — look inside `ti_drivers_config.c` in any CC2340 build folder and the field is right there, next to all the ones the GUI does expose. A developer who edits it to FORBID in the generated C and rebuilds will see the resulting CCFG honor that choice. But the field never surfaces in the GUI, and the GUI is the only CCFG entry point most teams ever touch. A designer who reads through the generated source, recognises `allowToolsClientMode` as a knob worth turning, and remembers to re-apply the edit after every SysConfig regeneration is a thin slice of the population. Most teams inherit the SysConfig default of ALLOW and never notice the knob exists.

That makes Path 2 broader than a per-customer misconfiguration. It's a "the official tooling didn't give you an easy reason to close it" attack, which in practice means the majority of production CC2340R5 applications carry `allowToolsClientMode = ALLOW` — not because the designer chose it, but because the designer was never asked. Both my EDG5 samples match that pattern, and I'd bet the broader field looks the same.

## What the real part was actually set to

Everything above is inference about "most parts." Here's one real part. The CCFG I read back through the opened bus (`0x4E020000`, decoded against `hw_ccfg.h`) says exactly what the inference predicted: the designer closed one door and left the rest at the factory default.

**`CCFG.permissions`** (offset 0x18, value `0x0AAAAAAA`) — each nibble is `0xA` ALLOW or `0x0` FORBID:

| Permission | State |
|-|-|
| **allowDebugPort** | **FORBID** |
| allowEnergyTrace | ALLOW |
| allowFlashVerify | ALLOW |
| **allowFlashProgram** | **ALLOW** |
| allowChipErase | ALLOW |
| **allowToolsClientMode** | **ALLOW** |
| allowFakeStby | ALLOW |
| allowReturnToFactory | ALLOW |

**`CCFG.debugCfg`** (last 48 B): `authorization = 0x00` (DBGFORBID) and `allowBldr = 0x00` (FORBID) — the debug port is shut at both the permission nibble and the authorization byte. The 64-bit `pwdId` is still `01 01 02 03 05 08 0d 15` — the Fibonacci sequence SysConfig ships as a placeholder, never changed. And `flashProt.writeEraseProt` is all `0xFF`: no per-sector write protection anywhere.

Read that table as an attack surface. Exactly one permission is closed — `allowDebugPort`, the one SysConfig puts front and centre as "Allow SWD Debug Port." Every other nibble is open:

- `allowToolsClientMode = ALLOW` is Path 2 — the TOOLS-mode promotion the glitch rides. That's the attack in this writeup.
- `allowFlashProgram = ALLOW`, with no WEPRA protection, is Path 3 — SACI can write a small loader and read the image straight out, **with no glitch at all**. On this part that's the *easier* attack; the glitch is almost a formality.
- `allowChipErase` and `allowReturnToFactory` are open too.

So the production device is hardened against the single attack its tooling makes obvious, and open to the ones it hides. One closed nibble, seven open — and the debug password left at the SDK's example value, which tells you nobody went looking.

The full run that produced the dump is in [`extraction-log.txt`](extraction-log.txt) — a 200-shot send-anchored pipeline, first OPEN at shot 64. It's worth a read for one detail: from shot 2 on, *every* boot brings the AHB-AP up (`IDR=84770001`) and flash reads back zero with a fault (`FLASH0=00000000(2)`) — TOOLS mode entered, bus alive, flash *isolated*. Then shot 64 flips to `FLASH0=20009000(0) OPEN=1`: the glitch dropped the FLBLCK lock on that boot, the vector table's initial stack pointer (`0x20009000`) reads back, and the full 512 KB image follows. That's the isolation and its defeat, one line apart.

## One glitch, the whole family

Two facts stack into something larger than one vulnerable product. First, from above: `allowToolsClientMode` isn't in SysConfig's GUI, so the overwhelming majority of shipped parts carry the default — ALLOW. Second, and this is the one that generalises: the attack is a *ROM* attack. The 854-cycle path, the LDR at `0x0f000c9a`, the FLBLCK store it feeds, the 48 MHz boot clock — none of it is application code. It's TI's boot ROM, mask-programmed, byte-identical on every CC2340R5 that leaves the fab and shared across the CC2340 family. The customer's firmware, their CCFG contents, their product — none of it moves those addresses or those cycle counts. Flash gets isolated by the same instruction at the same offset on every one of them.

So the calibration doesn't have to be redone per target. The 4448-sample offset and ~16 ns width aren't properties of my EDG5 label; they're properties of the silicon. Point the rig at any CC2340 with `allowToolsClientMode = ALLOW` — i.e. almost all of them — and the same send sequence, the same offset, the same pulse width open the bus. The two things that would normally force a re-characterisation per device — where the vulnerable instruction sits, and when it runs relative to a trigger you can see — are both fixed by the ROM. It's not a glitch tuned to a device. It's a glitch tuned to a ROM, and the ROM ships in everything.

The counter-measure is correspondingly narrow: there's exactly one bit that takes a chip out of scope, `allowToolsClientMode = FORBID`, and it's the one bit TI's GUI won't show you. Everything downstream of it — the glitch, the offset, the width — is out of the defender's hands, because it's in silicon they didn't write and can't change.

## Which attack wins

The layers target different attackers. `authorization = FORBID` stops a probe without the password. `allowDebugPort = FORBID` stops the normal boot path from reaching AHB-AP, by means of three instructions. Per-sector WEPRA stops SACI writes even when the global flash-write allow is open. The TOOLS tier promotion is gated by one byte compare. A maximally paranoid customer closes all of them, and then Path 1 is the only remaining door — and that door is weaker than the rest of the design. A customer who left `allowFlashProgram` open for OTA updates — which is most of them, because OTA is the whole reason to buy a wireless MCU — gives up Path 3 without any additional work. A customer who left `allowToolsClientMode` open gives up Path 2.

Each CCFG permission nibble looks like a boring configuration bit, and most customers set them based on "the dev board worked, ship it." But each nibble maps to a specific attack path in the ROM. You're not configuring debug. You're configuring which attack works on your chip. The probe script tells you which one in under two seconds.

## Final setup — the rig, minimally

Everything above is reconnaissance. Here's the actual bench that pulled flash, stripped to what a locked CC2340R5 attack needs: a Pico, one MOSFET, a supply switch, and seven wires.

**The crowbar.** The glitch is a voltage crowbar on the core rail — one N-channel MOSFET. I used an **SI2302** (SOT-23, logic-level: fully on from the Pico's 3.3 V, V_GS(th) under ~1.1 V, R_DS(on) under ~0.1 Ω). Gate on **Pico GP16**, drain on the **target VDDD core rail** (CC2340R5 pin 28 / ball D5 — the 1.28 V internal-regulator output and its decoupling cap), source to **GND**. GP16 idles low, MOSFET off. When the wavetable drives GP16 high for a few nanoseconds, the SI2302 shorts VDDD to ground, the core browns out mid-instruction, and the LDR at `0x0f000c9a` either reads garbage or never retires. The 3.3 V gate drive turns it hard on, so pulse sharpness is limited only by lead inductance — keep the gate and drain wires short and the ground return tight.

**Strictly necessary connections** (GP numbers, not header pins):

| Pico | Target | Why |
|-|-|-|
| GP18 | SWCLK | debug clock — the Pico drives it, so the trigger lives on-chip |
| GP19 | SWDIO | debug data |
| GP16 | SI2302 gate | crowbar pulse |
| — | SI2302 drain → VDDD (pin 28) | the rail being glitched |
| — | SI2302 source → GND | — |
| GP20 | supply-switch enable | POR between shots (must drop VDDS < 1.0 V) |
| GP17 | RESETN | holds the core in reset across the power cycle |
| GND | GND | common ground, kept short |

GP20 drives the **enable of a high-side load switch** between your bench 3.3 V and the target's VDDS. The Pico can't source the target's current, and — more to the point — the pipeline has to pull VDDS below ~1.0 V before each shot to clear the PMU_01 brown-out hang (the one erratum the recovery loop cares about). GP17 asserts RESETN by driving low and releases it high-Z, letting the target's own pull-up take it high — so the Pico clamps the core while the supply cycles and lets go once it's settled.

Two pins the attack does **not** use: **GP10** (the DIO24 charapp trigger — calibration only; the locked target exposes no such pin) and **GP21** (a scope-sync output held high across the glitch window — handy for catching the pulse on a DSO, irrelevant to the attack). If you leave a J-Link wired in parallel for comparison, disconnect its RESET line; the Pico owns nRST and the timing has to stay deterministic.

**The Pico firmware** does two jobs on one shot. It's the SWD/SACI/AHB-AP transport — dormant wake-up, DP bring-up, SACI mailbox, MEM-AP flash reads, byte-for-byte what a J-Link would send — *and* the glitch engine. The glitch engine is a DMA-fed PIO state machine clocking a wavetable to GP16 at the full 250 MHz: one word is 32 samples, each sample 4 ns, leading zeros set the offset and a run of ones sets the width. A second PIO runs SWD, so both live on the same shot without a pin collision or a timing handoff. The host talks to it over USB serial with one-letter commands — `Z` SACI probe, `A` AHB-AP probe, `L` flash read, `y` SWD-clock tune, and `K`, the send-anchored pipeline: POR, connect, enter SACI, arm the wavetable, send TOOLS_CLIENT, flush-and-anchor on the send edge, fire, then probe AHB-AP and read flash word 0 to decide OPEN.

**The host script** (`glitch_host.py`) is the campaign driver, and it never opens a J-Link on the Pico path. The sequence that extracts a part:

1. `--saci-probe` — confirm SWD wakes and SACI answers (`IDCODE=6BA02477`, `ARM=OK`).
2. `--tune-swd-pio` — find the fastest PIO SWD clock that reads DPIDR cleanly (25 MHz default; 50 MHz if the wiring is tight).
3. `--pipeline-sweep --pipeline-anchor send` — the attack: a grid of offset × width around the ROM-derived centre (4448 samples / 17.8 µs), POR per shot, fire-on-send, probe AHB-AP; on the first OPEN it dumps main flash and CCFG over `L`. Swap in `--pipeline-continue` to score every cell instead of stopping — the characterisation run that drew the ~6% plateau above.

The recommended first-run command on a fresh part: a tight grid centred on 17.94 µs, 40 shots per cell, scored to CSV. The glitch's optimal offset drifts a few tens of nanoseconds between builds (code placement moves the ROM anchor in XIP cache), so running this once per flashed firmware pins the peak before any extraction attempt:

```bash
./glitch_host.py --port /dev/ttyACM0 --swd-pio \
    --pipeline-sweep --pipeline-anchor send --pipeline-continue \
    --pipeline-omin-ns 17860 --pipeline-omax-ns 18020 --pipeline-ostep-ns 20 \
    --pipeline-wmin-ns 12 --pipeline-wmax-ns 20 --pipeline-wstep-ns 4 \
    --pipeline-retries 40 --pipeline-csv sweep_recharacterize.csv
```

The CSV's top-rated cell gives the `--pipeline-offset-ns` / `--pipeline-width-ns` for the single-point extraction run. That's the whole rig. The expensive part was never the hardware; it was knowing which 2 ns to aim at.

**Credit.** The glitcher this builds on is [kukas/pico-glitcher](https://github.com/kukas/pico-glitcher) — an RP2040 voltage-glitching setup for TI CC-series parts. That's where the crowbar-glitching foundation and the firmware/host skeleton come from. Everything CC2340-specific here is new on top of it: the Pico-driven SWD transport and ARM dormant wake-up, the SACI mailbox and AHB-AP layers, and the send-anchored Path-2 pipeline.

## Reference

Everything above came from the CC2340R5 boot ROM in Ghidra, the `saci_probe.py` script's output against several test chips, and cross-referencing both against TI's `cc23xx_dap_saci_util.gel` (plaintext, authoritative on the SACI mailbox protocol), the unstripped `libFlashCC23xx.so` inside UniFlash (where the flash key lives), and the `hw_memmap.h`, `hw_fcfg.h`, `hw_ccfg.h` headers in the SimpleLink SDK. The exploitation experiments are a separate story.

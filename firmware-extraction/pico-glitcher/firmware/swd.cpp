// SWD bit-bang (ADIv5 SW-DP) over SIO GPIO on GP18 (SWCLK) and GP19 (SWDIO).
// Reference: ARM IHI 0031E (ADIv5), figures 4-1 / 4-2 (write / read waveforms).

#include "swd.h"
#include "pico/stdlib.h"
#include "hardware/gpio.h"
#include "hardware/structs/sio.h"
#include "hardware/pio.h"
#include "swd_pio.pio.h"

#define SWD_CLK_MASK (1u << SWD_CLK_PIN)
#define SWD_IO_MASK  (1u << SWD_IO_PIN)

// Active transport (bit-bang by default so a flashed board always has a known-
// good SWD path; switch to PIO at runtime once its timing is validated).
static int swd_transport = SWD_TRANSPORT_BITBANG;

// PIO SWD state (pio1 so it never collides with the glitch engine on pio0).
#define SWD_PIO        pio1
static uint  swd_pio_sm     = 0;
static uint  swd_pio_offset = 0;
static bool  swd_pio_loaded = false;
static float swd_pio_clkdiv = 2.0f;    // ~25 MHz bit rate at 250 MHz sysclk (250/(5*2))

// SWCLK pacing. The old driver used a fixed 50 us half-cycle (10 kHz) so a
// bench logic analyser could capture cleanly; that made a single transaction
// ~4.6 ms, far too slow for timing-critical work (e.g. reading the SACI
// mailbox response inside a few-microsecond glitch window). The clock is now
// driven straight off the SIO registers with a runtime-tunable pad so it can
// run at MHz rates; raise swd_half_delay (serial 'w') only when you need a
// slow, capture-friendly trace.
static volatile uint32_t swd_half_delay = SWD_HALF_DELAY_DEFAULT;

void swd_set_half_delay(uint32_t n) { swd_half_delay = n; }

// Upfront settle in swd_dp_bringup() before the first IDCODE attempt. 1 s is
// safe for a cold POR; lower it (e.g. for a glitch sweep whose caller has
// already settled the target) to cut per-shot overhead. The retry loop still
// covers a DP that needs a little longer.
static uint32_t swd_bringup_ms = 1000;
void swd_set_bringup_ms(uint32_t m) { swd_bringup_ms = m; }

static inline void swd_pad(void) {
    uint32_t n = swd_half_delay;
    while (n--) __asm__ volatile ("nop");
}

static inline void clk_lo(void) { sio_hw->gpio_clr = SWD_CLK_MASK; swd_pad(); }
static inline void clk_hi(void) { sio_hw->gpio_set = SWD_CLK_MASK; swd_pad(); }

static inline void io_out(void) { sio_hw->gpio_oe_set = SWD_IO_MASK; }
static inline void io_in (void) { sio_hw->gpio_oe_clr = SWD_IO_MASK; }
static inline void io_w  (bool v) {
    if (v) sio_hw->gpio_set = SWD_IO_MASK; else sio_hw->gpio_clr = SWD_IO_MASK;
}
static inline bool io_r  (void) { return (sio_hw->gpio_in & SWD_IO_MASK) != 0u; }

// Host drives SWDIO at the start of the low phase (full half-period of setup
// before the rising edge); both sides sample on the rising edge.
static inline void write_bit_host(bool bit) {
    sio_hw->gpio_clr = SWD_CLK_MASK;   // clock low
    io_w(bit);                         // set data, then let it settle
    swd_pad();
    sio_hw->gpio_set = SWD_CLK_MASK;   // rising edge: target samples
    swd_pad();
}
// Target drives SWDIO; sample late in the low phase, after it has settled.
static inline bool read_bit_target(void) {
    sio_hw->gpio_clr = SWD_CLK_MASK;
    swd_pad();
    bool v = io_r();
    sio_hw->gpio_set = SWD_CLK_MASK;
    swd_pad();
    return v;
}

// One turnaround cycle: direction switches during this clock.
static inline void swd_trn(void) {
    io_in();                   // release SWDIO
    clk_lo(); clk_hi();
}

static void write_bits(uint32_t val, int nbits) {
    for (int i = 0; i < nbits; i++) write_bit_host((val >> i) & 1u);
}
static uint32_t read_bits(int nbits) {
    uint32_t v = 0;
    for (int i = 0; i < nbits; i++) if (read_bit_target()) v |= (1u << i);
    return v;
}

static uint32_t parity32(uint32_t v) {
    v ^= v >> 16; v ^= v >> 8; v ^= v >> 4; v ^= v >> 2; v ^= v >> 1;
    return v & 1u;
}

// Build the 8-bit SWD packet header.
// Bit layout (LSB first on wire):
//   b0 = Start = 1
//   b1 = APnDP
//   b2 = RnW
//   b3 = A[2]           (low bit of A[3:2])
//   b4 = A[3]           (high bit of A[3:2])
//   b5 = Parity(APnDP XOR RnW XOR A[2] XOR A[3])
//   b6 = Stop  = 0
//   b7 = Park  = 1
static uint8_t swd_header(bool apndp, bool rnw, uint8_t a23) {
    uint8_t h = 0x81;                                  // Start=1, Park=1
    if (apndp) h |= 0x02;
    if (rnw)   h |= 0x04;
    h |= (uint8_t)((a23 & 0x01u) << 3);                // A[2] -> b3
    h |= (uint8_t)((a23 & 0x02u) << 3);                // A[3] -> b4
    uint32_t pbits = (apndp ? 1u : 0) | (rnw ? 2u : 0) | ((uint32_t)a23 << 2);
    if (parity32(pbits)) h |= 0x20;                    // parity -> b5
    return h;
}

static bool swd_inited = false;

void swd_init(void) {
    // Idempotent: calling swd_init() again after an initial init would
    // momentarily reset the pin to input during gpio_init() and glitch the
    // SWCLK/SWDIO lines. That breaks the next line-reset's first few cycles
    // and makes the subsequent IDCODE read come back with a malformed ACK
    // (SWD_PROTO). Guarding keeps the pin state continuous across repeated
    // swd_dp_bringup() calls.
    if (swd_inited) {
        // Still make sure the lines are in idle (host-driven, SWCLK=1,
        // SWDIO=1) so a line reset starts from a known state.
        gpio_set_dir(SWD_CLK_PIN, GPIO_OUT); gpio_put(SWD_CLK_PIN, 1);
        gpio_set_dir(SWD_IO_PIN,  GPIO_OUT); gpio_put(SWD_IO_PIN,  1);
        return;
    }
    gpio_init(SWD_CLK_PIN);
    gpio_set_dir(SWD_CLK_PIN, GPIO_OUT);
    gpio_set_slew_rate(SWD_CLK_PIN, GPIO_SLEW_RATE_FAST);
    gpio_set_drive_strength(SWD_CLK_PIN, GPIO_DRIVE_STRENGTH_12MA);
    // Enable internal pull-down on SWCLK (matches TRM §5.3.1, which says the
    // target has its own pull-down — we help hold it low during any float).
    gpio_pull_down(SWD_CLK_PIN);
    gpio_put(SWD_CLK_PIN, 1);
    gpio_init(SWD_IO_PIN);
    gpio_set_dir(SWD_IO_PIN, GPIO_OUT);
    gpio_set_slew_rate(SWD_IO_PIN, GPIO_SLEW_RATE_FAST);
    gpio_set_drive_strength(SWD_IO_PIN, GPIO_DRIVE_STRENGTH_12MA);
    // Enable internal pull-up on SWDIO (TRM §5.3.1 says target has one too;
    // the double pull-up stiffens the "floating = high" semantics during
    // turnarounds so the target's wake-up detector sees a clean idle).
    gpio_pull_up(SWD_IO_PIN);
    gpio_put(SWD_IO_PIN, 1);
    swd_inited = true;
}

// ---- PIO SWD transport ----------------------------------------------------
// One "phase" per call: drive or sample `nbits` (1..32) clocked bits. Returns
// the sampled bits right-aligned LSB-first (meaningful only for reads).
static inline uint32_t swd_pio_phase(int nbits, bool drive, uint32_t data) {
    uint32_t ctrl = (uint32_t)(nbits - 1) | (drive ? (1u << 5) : 0u);
    pio_sm_put_blocking(SWD_PIO, swd_pio_sm, ctrl);
    pio_sm_put_blocking(SWD_PIO, swd_pio_sm, data);
    uint32_t raw = pio_sm_get_blocking(SWD_PIO, swd_pio_sm);
    return raw >> (32 - nbits);
}
static inline void     pio_write_bits(uint32_t v, int n) { (void)swd_pio_phase(n, true,  v); }
static inline uint32_t pio_read_bits (int n)             { return swd_pio_phase(n, false, 0); }
static inline void     pio_trn       (void)              { (void)swd_pio_phase(1, false, 0); }

void swd_pio_set_clkdiv(float div) {
    if (div < 1.0f) div = 1.0f;
    swd_pio_clkdiv = div;
    if (swd_pio_loaded && swd_transport == SWD_TRANSPORT_PIO) {
        pio_sm_set_clkdiv(SWD_PIO, swd_pio_sm, div);
        pio_sm_restart(SWD_PIO, swd_pio_sm);
    }
}

int swd_get_transport(void) { return swd_transport; }

void swd_set_transport(int t) {
    if (t == SWD_TRANSPORT_PIO) {
        swd_init();                         // ensure pins configured at least once
        if (!swd_pio_loaded) {
            swd_pio_sm     = pio_claim_unused_sm(SWD_PIO, true);
            swd_pio_offset = pio_add_program(SWD_PIO, &swd_program);
            swd_pio_loaded = true;
        }
        swd_program_init(SWD_PIO, swd_pio_sm, swd_pio_offset,
                         SWD_CLK_PIN, SWD_IO_PIN, swd_pio_clkdiv);
        swd_transport = SWD_TRANSPORT_PIO;
    } else {
        if (swd_pio_loaded) pio_sm_set_enabled(SWD_PIO, swd_pio_sm, false);
        // Hand the pins back to SIO and restore the bit-bang idle state.
        gpio_set_function(SWD_CLK_PIN, GPIO_FUNC_SIO);
        gpio_set_function(SWD_IO_PIN,  GPIO_FUNC_SIO);
        gpio_set_dir(SWD_CLK_PIN, GPIO_OUT); gpio_put(SWD_CLK_PIN, 1);
        gpio_set_dir(SWD_IO_PIN,  GPIO_OUT); gpio_put(SWD_IO_PIN,  1);
        swd_transport = SWD_TRANSPORT_BITBANG;
    }
}

// ARM dormant-to-SWD wake-up sequence per ADIv5.2 / ADIv6.
// The CC2340R5's SW-DP comes out of POR in DORMANT state — the legacy
// 0xE79E JTAG-to-SWD switch alone is ignored. The target only answers once
// it sees the selection alert + SW-DP activation code. All values go out
// LSB first.
//
// Sequence (from the J-Link capture):
//   1. >= 50 clocks SWDIO=1                          (J-Link sends 62)
//   2. 31 bits of JTAG->dormant   0x33BBBBBA         (31, NOT 32)
//   3. 8 clocks SWDIO=1
//   4. 128 bits selection alert, low 32-bit word first:
//           0x6209F392, 0x86852D95, 0xE3DDAFE9, 0x19BC0EA2
//   5. 4 clocks SWDIO=0
//   6. 8 bits SW-DP activation code 0x1A
//   7. >= 50 clocks SWDIO=1 line reset               (J-Link sends 56)
//   8. >= 2 clocks SWDIO=0 idle                      (J-Link sends 16)
//
// After this the FIRST transaction must be a DP IDCODE read — any other
// first transaction (e.g. ABORT write) and the DP stays locked.
// PIO variant of the dormant wake-up: identical bit stream, clocked by PIO.
static void swd_dormant_wakeup_pio(void) {
    pio_write_bits(0xFFFFFFFF, 32); pio_write_bits(0x3FFFFFFF, 30); // 62 ones
    pio_write_bits(0x33BBBBBA, 31);                                 // JTAG->dormant
    pio_write_bits(0xFF, 8);                                        // 8 ones
    pio_write_bits(0x6209F392, 32); pio_write_bits(0x86852D95, 32); // selection alert,
    pio_write_bits(0xE3DDAFE9, 32); pio_write_bits(0x19BC0EA2, 32); //   low word first
    pio_write_bits(0x0, 4);                                         // 4 zeros
    pio_write_bits(0x1A, 8);                                        // SW-DP activation code
    pio_write_bits(0xFFFFFFFF, 32); pio_write_bits(0x00FFFFFF, 24); // line reset, 56 ones
    pio_write_bits(0x0, 16);                                        // idle, 16 zeros
}

static void swd_dormant_wakeup(void) {
    if (swd_transport == SWD_TRANSPORT_PIO) { swd_dormant_wakeup_pio(); return; }
    io_out();

    // 1) 62 ones
    write_bits(0xFFFFFFFF, 32);
    write_bits(0x3FFFFFFF, 30);

    // 2) JTAG->dormant, 31 bits (not 32), LSB first
    write_bits(0x33BBBBBA, 31);

    // 3) 8 ones
    write_bits(0xFF, 8);

    // 4) 128-bit selection alert, LOW word first
    write_bits(0x6209F392, 32);
    write_bits(0x86852D95, 32);
    write_bits(0xE3DDAFE9, 32);
    write_bits(0x19BC0EA2, 32);

    // 5) 4 zeros
    write_bits(0x0, 4);

    // 6) SW-DP activation code, 8 bits
    write_bits(0x1A, 8);

    // 7) Line reset, 56 ones
    write_bits(0xFFFFFFFF, 32);
    write_bits(0x00FFFFFF, 24);

    // 8) Idle, 16 zeros
    write_bits(0x0, 16);
}

// Core transaction. ADIv5-compliant: on OK ACK, data phase proceeds; on
// WAIT/FAULT/PROTO ACK with overrun detect OFF (the DP default), the data
// phase is omitted.
//
//   READ OK   : 8 hdr | 1 trn | 3 ACK | 32 data | 1 parity | 1 trn = 46
//   WRITE OK  : 8 hdr | 1 trn | 3 ACK | 1 trn | 32 data | 1 parity  = 46
//   non-OK    : 8 hdr | 1 trn | 3 ACK | 1 trn                        = 13
//
// (We used to always clock the full 46-cycle data phase to match J-Link's
// wake-up phase, but that pattern only applies when the DP is dormant and
// NO_DRIVE anyway. Once the DP is live, clocking extra cycles after a WAIT
// ACK drives the target into FAULT.)
// PIO variant of the core transaction: same framing / ACK / turnaround / WAIT
// logic, each phase clocked by the PIO SM. SWDIO idles high via its pull-up
// after a turnaround, so no explicit park is needed.
static int swd_xfer_pio(bool apndp, bool rnw, uint8_t a23, uint32_t *data_io) {
    uint8_t hdr = swd_header(apndp, rnw, a23);
    pio_write_bits(hdr, 8);
    pio_trn();                              // trn 1: host -> target
    uint32_t ack = pio_read_bits(3);

    if (ack == 0x01u) {
        if (rnw) {
            uint32_t data = pio_read_bits(32);
            uint32_t par  = pio_read_bits(1);
            pio_trn();                      // trn 2: target -> host
            if (parity32(data) != par) return SWD_PROTO;
            *data_io = data;
        } else {
            pio_trn();                      // trn 2: target -> host
            pio_write_bits(*data_io, 32);
            pio_write_bits(parity32(*data_io), 1);
        }
        return SWD_OK;
    }
    pio_trn();                              // trn 2: target -> host (non-OK ACK)
    if (ack == 0x02u) return SWD_WAIT;
    if (ack == 0x04u) return SWD_FAULT;
    return SWD_PROTO;
}

static int swd_xfer(bool apndp, bool rnw, uint8_t a23, uint32_t *data_io) {
    if (swd_transport == SWD_TRANSPORT_PIO)
        return swd_xfer_pio(apndp, rnw, a23, data_io);

    uint8_t hdr = swd_header(apndp, rnw, a23);

    io_out();
    write_bits(hdr, 8);
    swd_trn();                             // trn 1: host -> target

    uint32_t ack = read_bits(3);

    if (ack == 0x01u) {                    // OK: do data phase
        if (rnw) {
            uint32_t data = read_bits(32);
            uint32_t par  = read_bit_target();
            swd_trn();                     // trn 2: target -> host
            io_out(); io_w(1);
            if (parity32(data) != par) return SWD_PROTO;
            *data_io = data;
        } else {
            swd_trn();                     // trn 2: target -> host
            io_out();
            write_bits(*data_io, 32);
            write_bit_host(parity32(*data_io));
            io_w(1);
        }
        return SWD_OK;
    }

    // Non-OK ACK: no data phase (overrun-off default).
    swd_trn();                             // trn 2
    io_out(); io_w(1);
    if (ack == 0x02u) return SWD_WAIT;
    if (ack == 0x04u) return SWD_FAULT;
    return SWD_PROTO;
}

static int swd_xfer_retry(bool apndp, bool rnw, uint8_t a23, uint32_t *data_io) {
    int r = SWD_WAIT;
    for (int i = 0; i < 40; i++) {
        r = swd_xfer(apndp, rnw, a23, data_io);
        if (r != SWD_WAIT) break;
    }
    return r == SWD_WAIT ? SWD_TIMEOUT : r;
}

int swd_dp_read (uint8_t reg, uint32_t *val) {
    return swd_xfer_retry(false, true,  reg & 0x03u, val);
}
int swd_dp_write(uint8_t reg, uint32_t val) {
    return swd_xfer_retry(false, false, reg & 0x03u, &val);
}

// AP reads are posted: issue the AP read (data returns the PREVIOUS result),
// then read DP_RDBUFF to pick up our result.
int swd_ap_read(uint8_t reg, uint32_t *val) {
    uint32_t dummy;
    int r = swd_xfer_retry(true, true, reg & 0x03u, &dummy);
    if (r != SWD_OK) return r;
    return swd_xfer_retry(false, true, DP_RDBUFF, val);
}
int swd_ap_write(uint8_t reg, uint32_t val) {
    return swd_xfer_retry(true, false, reg & 0x03u, &val);
}

int swd_read_idcode(uint32_t *idcode) {
    return swd_dp_read(DP_IDCODE, idcode);
}

int swd_dp_bringup(void) {
    swd_init();

    // Let the target finish its POR / boot before probing — the SW-DP only
    // comes alive mid-boot per TRM §5.3.1. Tunable (swd_set_bringup_ms) so a
    // sweep that has already settled the target isn't charged the full 1 s.
    sleep_ms(swd_bringup_ms);

    // ADIv5.2 bring-up: dormant wake-up, then DP IDCODE read FIRST. No
    // other transaction may precede the IDCODE read or the DP stays locked.
    // The wake-up sequence is idempotent (it works whether or not the DP is
    // already awake), so no legacy JTAG->SWD fallback is needed.
    uint32_t id = 0;
    int r = SWD_PROTO;
    for (int attempt = 0; attempt < 6; attempt++) {
        swd_dormant_wakeup();
        r = swd_read_idcode(&id);
        if (r == SWD_OK) break;
        // Park bus idle (SWCLK=0, SWDIO=1) and wait before retrying.
        gpio_put(SWD_CLK_PIN, 0);
        gpio_put(SWD_IO_PIN,  1);
        sleep_ms(500);
    }
    if (r != SWD_OK) return r;

    // Clear any sticky errors that might be latched from a previous session.
    r = swd_dp_write(DP_ABORT, DP_ABORT_CLEAR_ALL);
    if (r != SWD_OK) return r;

    // Power up the CDBG and CSYS domains.
    r = swd_dp_write(DP_CTRLSTAT, DP_POWERUP_REQ);
    if (r != SWD_OK) return r;

    uint32_t stat = 0;
    for (int i = 0; i < 400; i++) {
        r = swd_dp_read(DP_CTRLSTAT, &stat);
        if (r != SWD_OK) return r;
        if ((stat & DP_POWERUP_ACK_MASK) == DP_POWERUP_ACK_MASK) return SWD_OK;
    }
    return SWD_TIMEOUT;
}

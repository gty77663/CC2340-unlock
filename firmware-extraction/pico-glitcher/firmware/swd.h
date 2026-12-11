// Pico-driven SWD (ADIv5 SW-DP) for talking to the CC2340R5.
// Bit-banged on SIO GPIO. Target wire clock ~1-2 MHz at 250 MHz sys clock.
//
// Pins:
//   GP18  SWCLK (output, push-pull)
//   GP19  SWDIO (bidirectional, direction switched per phase)
//
// Return codes mirror ADIv5 ACK plus local errors.
#ifndef SWD_H
#define SWD_H

#include <stdint.h>
#include <stdbool.h>

#define SWD_CLK_PIN  18
#define SWD_IO_PIN   19

// SWCLK half-period padding: extra nop iterations added to each clock phase.
// 0 = flat-out bit-bang (bus limited only by GPIO store timing, ~tens of MHz
// at 250 MHz sysclk); larger = slower, for clean logic-analyser capture.
// Each iteration is ~4 ns plus loop overhead. Runtime-tunable via
// swd_set_half_delay() (serial 'w'). As a rough guide at 250 MHz sysclk:
//   0   -> fastest (verify on a scope; may be too fast for long bench wires)
//   ~4  -> a few MHz (default, calibrate against your wiring)
//   ~4000 -> ~10 kHz, the old capture-friendly speed
#define SWD_HALF_DELAY_DEFAULT  4

#define SWD_OK      0    // ACK OK
#define SWD_WAIT    1    // ACK WAIT
#define SWD_FAULT   2    // ACK FAULT
#define SWD_PROTO   3    // bad ACK encoding / parity error / no response
#define SWD_TIMEOUT 4    // persistent WAIT past retry budget

// DP register addresses (A[3:2])
#define DP_IDCODE   0    // read
#define DP_ABORT    0    // write
#define DP_CTRLSTAT 1    // read / write (CTRLSEL=0)
#define DP_SELECT   2    // write
#define DP_RDBUFF   3    // read

#define DP_ABORT_CLEAR_ALL  0x1E   // STKCMPCLR|STKERRCLR|WDERRCLR|ORUNERRCLR
#define DP_POWERUP_REQ      0x50000000   // CDBGPWRUPREQ | CSYSPWRUPREQ
#define DP_POWERUP_ACK_MASK 0xA0000000   // CDBGPWRUPACK | CSYSPWRUPACK

#ifdef __cplusplus
extern "C" {
#endif

// SWD transport: bit-bang (default, proven) or PIO (fast, deterministic;
// validate edge timing on a scope before trusting it).
#define SWD_TRANSPORT_BITBANG 0
#define SWD_TRANSPORT_PIO     1

void swd_init(void);
void swd_set_half_delay(uint32_t n);    // bit-bang SWCLK half-period padding (speed)
void swd_set_bringup_ms(uint32_t m);    // upfront settle in swd_dp_bringup (default 1000)
void swd_set_transport(int t);          // select BITBANG or PIO (re-muxes the pins)
int  swd_get_transport(void);
void swd_pio_set_clkdiv(float div);     // PIO bit rate: bit_hz ~= clk_sys/(5*div)

int  swd_dp_read (uint8_t reg, uint32_t *val);
int  swd_dp_write(uint8_t reg, uint32_t val);
int  swd_ap_read (uint8_t reg, uint32_t *val);   // uses current DP_SELECT bank
int  swd_ap_write(uint8_t reg, uint32_t val);

int  swd_dp_bringup(void);              // line reset + read IDCODE + ABORT clear + CTRLSTAT powerup
int  swd_read_idcode(uint32_t *idcode); // one-shot IDCODE read (does not touch CTRLSTAT)

#ifdef __cplusplus
}
#endif

#endif // SWD_H

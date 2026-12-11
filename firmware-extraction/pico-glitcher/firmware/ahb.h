// AHB-AP (MEM-AP) access over the CC2340R5 SW-DP.
//
// The AHB-AP is APSEL=0 on this target (confirmed on the wire: a J-Link
// memory read uses DP SELECT=0x00000000, CSW=0x23000002, and reads CPUID at
// 0xE000ED00 = 0x410CC601, the Cortex-M0+ ID). On a locked part the AHB-AP
// is gated off and its IDR reads 0 / accesses FAULT; once debug is opened
// (e.g. SACI TOOLS tier or a successful glitch) the IDR reads non-zero and
// system memory becomes readable.
//
// These helpers assume swd_dp_bringup() has already run (DP powered up).
#ifndef AHB_H
#define AHB_H

#include <stdint.h>

// Status codes for the error-aware block reader (distinct from SWD_*).
#define AHB_OK        0    // all words read, data valid
#define AHB_ISOLATED  1    // a MEM-AP access FAULTed: the region is firewalled
                           // / isolated (e.g. flash isolated in TOOLS tier).
                           // The DP sticky error has been cleared.
#define AHB_SWDERR    2    // SWD transport failure (DP down, no ACK, parity)

#ifdef __cplusplus
extern "C" {
#endif

// Read the AHB-AP IDR (APSEL=0, bank 0xF, reg 0xFC). Non-zero => AHB-AP is
// alive and the core memory bus is reachable. Returns an SWD_* code.
int ahb_read_idr(uint32_t *idr);

// 32-bit system-memory read / write through the AHB-AP (CSW = word access,
// auto-increment off; TAR reloaded per access). Returns an SWD_* code. On a
// MEM-AP FAULT the read clears the DP sticky error and sets *val = 0 before
// returning SWD_FAULT, so the link stays usable.
int ahb_read32 (uint32_t addr, uint32_t *val);
int ahb_write32(uint32_t addr, uint32_t  val);

// Read `nwords` 32-bit words into buf via the AHB-AP with auto-increment.
// Returns AHB_OK / AHB_ISOLATED / AHB_SWDERR. On AHB_ISOLATED, *fault_index
// (if non-NULL) is the word that faulted; words before it are valid, words
// from it on are 0, and the DP sticky error has been cleared so the caller
// can keep talking to the target. nwords must be <= the caller's buffer.
int ahb_read_mem(uint32_t addr, uint32_t *buf, int nwords, int *fault_index);

#ifdef __cplusplus
}
#endif

#endif // AHB_H

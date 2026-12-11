// AHB-AP (MEM-AP) access over the CC2340R5 SW-DP. See ahb.h.

#include "ahb.h"
#include "swd.h"

// DP SELECT values: APSEL=0 (AHB-AP), with APBANKSEL in the low nibble.
#define AHB_SEL_BANK0   0x00000000u   // CSW / TAR / DRW
#define AHB_SEL_BANKF   0x000000F0u   // IDR at reg 0xFC

// MEM-AP register indices for swd_ap_*: a23 = reg, byte offset = reg<<2.
//   reg0 -> 0x00 CSW, reg1 -> 0x04 TAR, reg3 -> 0x0C DRW, reg3@bankF -> 0xFC IDR
#define MEMAP_CSW   0
#define MEMAP_TAR   1
#define MEMAP_DRW   3
#define MEMAP_IDR   3

// CSW: DbgSwEnable + HPROT1 (privileged data) + Size=word(2), AddrInc=off.
// Same value a J-Link uses on this target.
#define AHB_CSW_WORD      0x23000002u
// AddrInc = single (increment by access size) for block transfers.
#define AHB_CSW_WORD_INC  0x23000012u

static inline int sel(uint32_t s) { return swd_dp_write(DP_SELECT, s); }

// Clear the DP sticky error flags via ABORT. A MEM-AP access that hits a
// firewalled/isolated region sets CTRL/STAT.STICKYERR; once that is latched
// every following AP transaction returns FAULT until it is cleared, so we
// must clear it before carrying on.
static inline void ahb_clear_sticky(void) {
    swd_dp_write(DP_ABORT, DP_ABORT_CLEAR_ALL);
}

int ahb_read_idr(uint32_t *idr) {
    int r = sel(AHB_SEL_BANKF);
    if (r != SWD_OK) return r;
    return swd_ap_read(MEMAP_IDR, idr);
}

int ahb_read32(uint32_t addr, uint32_t *val) {
    int r = sel(AHB_SEL_BANK0);
    if (r != SWD_OK) return r;
    if ((r = swd_ap_write(MEMAP_CSW, AHB_CSW_WORD)) != SWD_OK) return r;
    if ((r = swd_ap_write(MEMAP_TAR, addr))         != SWD_OK) return r;
    r = swd_ap_read(MEMAP_DRW, val);
    if (r == SWD_FAULT) { *val = 0; ahb_clear_sticky(); }
    return r;
}

int ahb_write32(uint32_t addr, uint32_t val) {
    int r = sel(AHB_SEL_BANK0);
    if (r != SWD_OK) return r;
    if ((r = swd_ap_write(MEMAP_CSW, AHB_CSW_WORD)) != SWD_OK) return r;
    if ((r = swd_ap_write(MEMAP_TAR, addr))         != SWD_OK) return r;
    return swd_ap_write(MEMAP_DRW, val);
}

int ahb_read_mem(uint32_t addr, uint32_t *buf, int nwords, int *fault_index) {
    if (fault_index) *fault_index = -1;
    if (sel(AHB_SEL_BANK0) != SWD_OK)                     { ahb_clear_sticky(); return AHB_SWDERR; }
    if (swd_ap_write(MEMAP_CSW, AHB_CSW_WORD_INC) != SWD_OK) { ahb_clear_sticky(); return AHB_SWDERR; }
    if (swd_ap_write(MEMAP_TAR, addr) != SWD_OK)          { ahb_clear_sticky(); return AHB_SWDERR; }
    for (int i = 0; i < nwords; i++) {
        uint32_t a = addr + (uint32_t)i * 4u;
        // The AHB-AP auto-increment wraps within each 1 KB TAR window; reload
        // TAR when we cross one.
        if (i && (a & 0x3FFu) == 0) {
            if (swd_ap_write(MEMAP_TAR, a) != SWD_OK) { ahb_clear_sticky(); return AHB_SWDERR; }
        }
        int rr = swd_ap_read(MEMAP_DRW, &buf[i]);
        if (rr == SWD_FAULT) {
            // Region is firewalled/isolated from here on (e.g. flash isolated
            // in TOOLS tier). Zero the rest, clear the sticky error, report.
            for (int j = i; j < nwords; j++) buf[j] = 0;
            if (fault_index) *fault_index = i;
            ahb_clear_sticky();
            return AHB_ISOLATED;
        }
        if (rr != SWD_OK) { ahb_clear_sticky(); return AHB_SWDERR; }
    }
    return AHB_OK;
}

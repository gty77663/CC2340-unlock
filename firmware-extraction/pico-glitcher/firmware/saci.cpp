// SACI client over Pico-driven SWD. Protocol constants copied from
// ../saci-tools/saci_probe.py so this talks the same wire format a J-Link
// does; only the physical SWD driver is different.

#include "saci.h"
#include "swd.h"
#include "pico/stdlib.h"

static int sel_ap(uint32_t s) { return swd_dp_write(DP_SELECT, s); }

// Return codes from saci_arm encode which step failed so the host can diagnose
// without needing JTAG analyser access:
//   -10..-14 : first swd_dp_bringup failed (-10 - SWD code)
//   -20      : could not SELECT the SEC-AP RST bank
//   -30..-34 : second swd_dp_bringup (post-RST) failed (-30 - SWD code)
//   -40      : could not SELECT the SEC-AP MB bank
int saci_arm(void) {
    int r = swd_dp_bringup();
    if (r != SWD_OK) return -10 - r;

    // Switch to SEC-AP RSTCTL bank and request a reset-into-SACI.
    if (sel_ap(SEC_AP_RST_SELECT) != SWD_OK) return -20;

    // This write *will* cause the target to reset; the AP transaction itself
    // may come back WAIT/FAULT and we don't care. Match saci_probe.py which
    // wraps this write in try/except.
    (void)swd_ap_write(SEC_AP_RSTCTL_REG, SEC_AP_RSTCTL_ARM);

    // Wait for the ROM to come back up through its CCFG validation and reach
    // SACI_ProcessCommand. 50 ms is marginal on a cold-boot path; 150 ms is
    // comfortable and still fast.
    sleep_ms(150);

    // DP powered down briefly during the reset; bring it back up.
    r = swd_dp_bringup();
    if (r != SWD_OK) return -30 - r;

    // Switch to the mailbox bank and drain any stale response words.
    if (sel_ap(SEC_AP_MB_SELECT) != SWD_OK) return -40;
    for (int i = 0; i < 16; i++) {
        uint32_t ctl;
        if (swd_ap_read(SACI_RXCTL, &ctl) != SWD_OK) break;
        if (!(ctl & 1u)) break;
        uint32_t discard;
        swd_ap_read(SACI_RXD, &discard);
    }
    return SACI_OK;
}

// Wait for TXCTL bit 0 (TX fifo busy) to clear. Match saci_probe.py's budget.
static int wait_tx_ready(void) {
    for (int i = 0; i < 20000; i++) {
        uint32_t ctl;
        if (swd_ap_read(SACI_TXCTL, &ctl) != SWD_OK) return SACI_ERR_SWD;
        if (!(ctl & 1u)) return SACI_OK;
    }
    return SACI_ERR_TXTO;
}

// Send one 32-bit word to the mailbox. `first` tags the header word.
static int saci_send(uint32_t word, bool first) {
    int r = wait_tx_ready();
    if (r != SACI_OK) return r;
    if (swd_ap_write(SACI_TXCTL, first ? 0x02u : 0x00u) != SWD_OK) return SACI_ERR_SWD;
    if (swd_ap_write(SACI_TXD,   word)                   != SWD_OK) return SACI_ERR_SWD;
    return SACI_OK;
}

// Send a command header word (the mailbox "first word") without waiting for
// the response. Used by the glitch pipeline so the fire can be armed between
// the send and the response. Assumes the mailbox bank is already selected
// (saci_arm leaves it that way).
int saci_send_hdr(uint32_t hdr) {
    int r = wait_tx_ready();
    if (r != SACI_OK) return r;
    if (swd_ap_write(SACI_TXCTL, 0x02u) != SWD_OK) return SACI_ERR_SWD;
    if (swd_ap_write(SACI_TXD,   hdr)   != SWD_OK) return SACI_ERR_SWD;
    return SACI_OK;
}

// Send a header and return on a DETERMINISTIC anchor for the send-anchored
// glitch pipeline ('K'). After the (posted) TXD write we issue ONE unconditional
// AP read -- NOT a poll loop -- which does two jobs: it flushes the posted TXD
// write out to the target so the command is actually delivered (no RX poll like
// 'J'), and its final SWD clock edge is a fixed-length, Pico-emitted anchor with
// no poll quantisation. A loop (e.g. wait_tx_ready) would re-introduce the very
// jitter we are removing, so it is deliberately avoided. The target ROM then
// consumes the word within its ~24-cycle receive poll (<< one SWD read period),
// and that 24-cycle receive granularity -- not anything on the SWD side -- is
// the sole residual timing uncertainty between this anchor and the ROM path.
int saci_send_hdr_anchored(uint32_t hdr) {
    int r = saci_send_hdr(hdr);
    if (r != SACI_OK) return r;
    uint32_t dummy;
    (void)swd_ap_read(SACI_TXCTL, &dummy);   // flush + fixed-length anchor edge
    return SACI_OK;
}

// One-shot poll of the RX-ready bit. 1 = a response word is waiting, 0 = not
// yet, <0 = SWD transport error. Kept minimal so the poll loop stays tight.
int saci_rx_ready(void) {
    uint32_t ctl;
    if (swd_ap_read(SACI_RXCTL, &ctl) != SWD_OK) return -1;
    return (ctl & 1u) ? 1 : 0;
}

// Wait for RXCTL bit 0 (RX data available) and read one word.
static int saci_recv(uint32_t *word) {
    for (int i = 0; i < 400000; i++) {
        uint32_t ctl;
        if (swd_ap_read(SACI_RXCTL, &ctl) != SWD_OK) return SACI_ERR_SWD;
        if (ctl & 1u) {
            if (swd_ap_read(SACI_RXD, word) != SWD_OK) return SACI_ERR_SWD;
            return SACI_OK;
        }
    }
    return SACI_ERR_RXTO;
}

// VERIFY_MAIN blank-check on one 2 KB sector. Read-only: it never programs
// flash, it only asks the ROM whether the sector reads as all-0xFF. Mirrors
// verify_blank_sector() in saci_probe.py (header 0x80000110, params addr /
// length 0x800 / crc 0). Returns the response result byte, or a SACI_ERR_*.
int saci_verify_blank(uint32_t addr) {
    uint32_t params[3] = { addr, FLASH_SECTOR_SIZE, 0 };
    uint32_t hdr = 0;
    int wc = 0;
    int r = saci_cmd(SACI_HDR_VERIFY_BLANK, params, 3, &hdr, nullptr, 0, &wc);
    if (r != SACI_OK) return r;
    return saci_hdr_result(hdr);
}

int saci_cmd(uint32_t first_word,
             const uint32_t *params, int nparams,
             uint32_t *resp_hdr,
             uint32_t *resp_data, int max_resp_data,
             int *actual_wc) {
    int r = saci_send(first_word, true);
    if (r != SACI_OK) return r;
    for (int i = 0; i < nparams; i++) {
        r = saci_send(params[i], false);
        if (r != SACI_OK) return r;
    }
    // Drain any residual TX before polling RX, same as saci_probe.py.
    (void)wait_tx_ready();

    uint32_t hdr;
    r = saci_recv(&hdr);
    if (r != SACI_OK) return r;
    *resp_hdr = hdr;

    int rwc    = (int)saci_hdr_wc(hdr);
    if (actual_wc) *actual_wc = rwc;
    int to_read = rwc < max_resp_data ? rwc : max_resp_data;
    for (int i = 0; i < to_read; i++) {
        r = saci_recv(&resp_data[i]);
        if (r != SACI_OK) return SACI_ERR_RESP;
    }
    // If the target sent more words than our buffer holds, drain the rest so
    // the mailbox doesn't wedge the next command.
    for (int i = to_read; i < rwc; i++) {
        uint32_t discard;
        if (saci_recv(&discard) != SACI_OK) break;
    }
    return SACI_OK;
}

// PROG_CCFG wire format (matches saci-tools/saci_flash.py's "ccfg" subcommand):
//   TX = [header 0x0000000C, SACI_FLASH_KEY, 512 CCFG words LE]
//   RX = response header carrying the result byte in bits 16..23.
// The CCFG target address (0x4E020000) is implied by the command.
int saci_prog_ccfg(const uint32_t words[CCFG_WORDS]) {
    // first word 0x0000000C = cmd=0x0C, seq=0, wc=0 — exactly what saci_flash.py sends
    const uint32_t first = (uint32_t)SACI_CMD_PROG_CCFG;
    int r = saci_send(first, true);
    if (r != SACI_OK) return r;
    r = saci_send(SACI_FLASH_KEY, false);
    if (r != SACI_OK) return r;
    for (int i = 0; i < CCFG_WORDS; i++) {
        r = saci_send(words[i], false);
        if (r != SACI_OK) return r;
    }
    (void)wait_tx_ready();

    uint32_t hdr;
    r = saci_recv(&hdr);
    if (r != SACI_OK) return r;
    // Any response-data words (unexpected for PROG_CCFG, but drain for safety).
    int rwc = (int)saci_hdr_wc(hdr);
    for (int i = 0; i < rwc; i++) {
        uint32_t discard;
        if (saci_recv(&discard) != SACI_OK) break;
    }
    return (int)saci_hdr_result(hdr);
}

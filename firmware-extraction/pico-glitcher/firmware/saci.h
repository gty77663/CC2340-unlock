// SACI client over Pico-driven SWD. Mirrors the pylink-driven version
// in ../saci-tools/saci_probe.py.
//
// Mailbox is in SEC-AP, which is APSEL=2 on the CC2340R5 SW-DP.
//   SEC-AP RSTCTL bank (reset/arm into SACI): SELECT = 0x02000010
//     Write 0x5C to reg 2 to request "reset into SACI".
//   SEC-AP mailbox bank                     : SELECT = 0x02000000
//     Within that bank: TXD=reg0, TXCTL=reg1, RXD=reg2, RXCTL=reg3.
//
// Request header word (host -> target):
//   cmd_id (bits 7:0) | seq (bits 15:8) | wc (bits 31:16)
// where wc is a 16-bit word-count field and bit15 of it (bit31 of the word)
// is the VERIFY_MAIN blank-check flag. Data words follow the header.
//
// Response header word (target -> host):
//   cmd_id (bits 7:0) | seq (bits 15:8) | result (bits 23:16) | rwc (bits 31:24)
// rwc is the number of data words that follow. Result codes match RESULTS[]
// in saci_probe.py.
//
// The ready-made SACI_HDR_* constants below are byte-identical to the words
// saci_probe.py puts on the wire; use them for the fixed probes.

#ifndef SACI_H
#define SACI_H

#include <stdint.h>
#include <stdbool.h>

#define SEC_AP_RST_SELECT  0x02000010u
#define SEC_AP_MB_SELECT   0x02000000u
#define SEC_AP_RSTCTL_REG  2             // in RST bank
#define SEC_AP_RSTCTL_ARM  0x5C          // "reset into SACI" request value

#define SACI_TXD    0
#define SACI_TXCTL  1
#define SACI_RXD    2
#define SACI_RXCTL  3

// SACI command IDs.
#define SACI_CMD_NOP            0x01
#define SACI_CMD_GET_DIE_ID     0x03
#define SACI_CMD_GET_CCFG_UREC  0x04
#define SACI_CMD_REQ_PWD_ID     0x05
#define SACI_CMD_EXIT_SACI_HALT 0x07
#define SACI_CMD_PROG_CCFG      0x0C   // flash-write destination = CCFG @ 0x4E020000
#define SACI_CMD_VERIFY_MAIN    0x10
#define SACI_CMD_TOOLS_CLIENT   0x17

// PROG_CCFG / PROG_MAIN gate key. A wrong value triggers a destructive
// tamper-erase on the target (see the writeup for why this is single-shot).
#define SACI_FLASH_KEY          0xB7E3A08Fu

// CCFG geometry (as laid out in the CC2340 TRM §9.2 Table 9-2).
#define CCFG_ADDR               0x4E020000u
#define CCFG_SIZE               0x800       // 2048 bytes
#define CCFG_WORDS              512

// Ready-made request headers, byte-for-byte as saci_probe.py sends them.
// (The read probes carry wc=1 in bits 31:16; VERIFY_MAIN carries the data
// words separately and uses the wc field only for the blank-check flag.)
#define SACI_HDR_NOP            0x00010001u
#define SACI_HDR_GET_DIE_ID     0x00010003u
#define SACI_HDR_GET_CCFG_UREC  0x00010004u
#define SACI_HDR_REQ_PWD_ID     0x00010005u
#define SACI_HDR_EXIT           0x00010007u
#define SACI_HDR_TOOLS_CLIENT   0x00010017u
#define SACI_HDR_VERIFY_BLANK   0x80000110u  // VERIFY_MAIN + blank-check flag
#define SACI_HDR_VERIFY_CRC     0x00000110u  // VERIFY_MAIN, CRC32 compare

// VERIFY_MAIN geometry: 256 main-flash sectors of 2 KB across [0, 0x80000).
#define FLASH_SECTOR_SIZE   0x800
#define FLASH_SECTOR_COUNT  256

// SACI result codes (low byte of word[0], bits 16..23 of the response header).
#define SACI_RES_SUCCESS       0x00
#define SACI_RES_NOT_ALLOWED   0x86
#define SACI_RES_BLANK_CHECK   0x89

#define SACI_OK          0
#define SACI_ERR_SWD    -1    // SWD transaction failure
#define SACI_ERR_TXTO   -2    // timeout waiting for TXCTL ready
#define SACI_ERR_RXTO   -3    // timeout waiting for RXCTL ready
#define SACI_ERR_RESP   -4    // resp data read failed

#ifdef __cplusplus
extern "C" {
#endif

// Full "arm" sequence: DP bring-up -> SEC-AP RSTCTL=0x5C -> wait -> DP bring-up
// again -> switch to mailbox bank -> drain RXD. Leaves the mailbox ready for
// saci_cmd(). Returns 0 on success.
int saci_arm(void);

// Timing-critical pipeline helpers (for the glitch path): send a command
// header word to the mailbox WITHOUT waiting for the response, and poll the
// RX-ready bit so the caller can fire a glitch the instant it flips.
int saci_send_hdr(uint32_t hdr);   // SACI_OK / SACI_ERR_*
int saci_send_hdr_anchored(uint32_t hdr); // send + wait TX-empty; last read = glitch anchor
int saci_rx_ready(void);           // 1 = response word ready, 0 = not, <0 = SWD error

// Build and send one SACI command, then collect the response.
//   first_word: already-encoded command header (rwc<<24 | result<<16 | seq<<8 | cmd)
//   params / nparams: additional 32-bit data words to send after the header
//   resp_hdr: out, response header word
//   resp_data: out buffer for response data words (may be NULL if max_resp_data==0)
//   max_resp_data: capacity of resp_data; actual words read = min(resp_wc, max_resp_data)
//   actual_wc: out, actual rwc from the response header (may exceed max_resp_data)
int saci_cmd(uint32_t first_word,
             const uint32_t *params, int nparams,
             uint32_t *resp_hdr,
             uint32_t *resp_data, int max_resp_data,
             int *actual_wc);

// Build a request header word: wc is the 16-bit word-count field (bit15 =
// VERIFY_MAIN blank-check flag).
static inline uint32_t saci_mk_hdr(uint8_t cmd, uint8_t seq, uint16_t wc) {
    return (uint32_t)cmd | ((uint32_t)seq << 8) | ((uint32_t)wc << 16);
}

// VERIFY_MAIN blank-check on one 2 KB sector. Returns the SACI result byte:
//   0x00 blank, 0x89 not blank, 0x86 denied (allowFlashVerify FORBID).
// Negative values are SACI_ERR_* transport failures.
int saci_verify_blank(uint32_t addr);

// PROG_CCFG: write a complete 2048-byte (512-word, little-endian) CCFG image to
// 0x4E020000. The host is responsible for assembling the full CCFG with all
// four part-CRCs correct (bootCfg/central/userRec/debugCfg per TRM §9.2) and
// for honouring allowFlashProgram on the target's CURRENT CCFG. Returns the
// SACI result byte on success, or a negative SACI_ERR_* on transport failure.
// DESTRUCTIVE: changes the chip's debug-lock state. Only call after a
// successful glitch has opened AHB-AP and the host has confirmed that the
// target's current CCFG permits flash programming.
int saci_prog_ccfg(const uint32_t words[CCFG_WORDS]);

// Extract fields from the response header.
static inline uint8_t saci_hdr_cmd   (uint32_t h) { return (uint8_t)(h & 0xFFu); }
static inline uint8_t saci_hdr_seq   (uint32_t h) { return (uint8_t)((h >> 8)  & 0xFFu); }
static inline uint8_t saci_hdr_result(uint32_t h) { return (uint8_t)((h >> 16) & 0xFFu); }
static inline uint8_t saci_hdr_wc    (uint32_t h) { return (uint8_t)((h >> 24) & 0xFFu); }

#ifdef __cplusplus
}
#endif

#endif // SACI_H

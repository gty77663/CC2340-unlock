/* charapp.c - CC2340R5 glitch characterization target (runs on the UNLOCKED part)
 *
 * Purpose: give the glitch rig a KNOWN, graduated success signal that the locked
 * ROM cannot. It raises DIO24 as a hardware trigger right before a deterministic
 * counter loop, runs the loop, then stores the result in fixed SRAM. Read the
 * result over SWD (AHB-AP, open in unlocked mode): result != expected == a proven,
 * computation-corrupting glitch. The DIO24 edge (-> Pico GP10) lets the glitcher
 * trigger with ns jitter instead of the ROM's +/-us HFOSC jitter.
 *
 * Flash at 0x00000000 with an OPEN CCFG (authorization=open, allowDebugPort=allow,
 * pAppVtor=0x0). The chip free-runs this forever; the glitcher does NOT reset it -
 * it waits for a DIO24 rising edge, fires into that loop iteration, and the host
 * reads RESULT.
 *
 * Fixed SRAM result block (read these over AHB-AP):
 *   0x20001000 RESULT   last loop's count
 *   0x20001004 DONE     0xC0FFEE once a loop has completed
 *   0x20001008 EXPECT   the expected count (== LOOP_N)
 *   0x2000100C RUNS     number of completed loops (increments forever)
 *
 * Build: see build.sh (arm-none-eabi-gcc, cortex-m0plus, -> charapp.bin).
 */
#include <stdint.h>

#define REG(a)      (*(volatile uint32_t *)(a))
#define CLKENSET0   0x40020014u          /* CLKCTL: set bit0 to enable GPIO clock */
#define IOC24       0x40003160u          /* IOC: DIO24 config (0 = GPIO output) */
#define GPIO_DOESET 0x40023510u          /* output-enable set */
#define GPIO_DOUTSET 0x40023210u         /* data-out set */
#define GPIO_DOUTCLR 0x40023220u         /* data-out clear */
#define DIO24_BIT   (1u << 24)

#define RESULT  REG(0x20001000u)
#define DONE    REG(0x20001004u)
#define EXPECT  REG(0x20001008u)
#define RUNS    REG(0x2000100Cu)

#define LOOP_N  5000u                    /* expected count; loop ~0.7 ms @48 MHz */

extern uint32_t _estack;
void reset_handler(void);
void default_handler(void) { for(;;){} }   /* trap faults instead of jumping to garbage */

/* Cortex-M0+ vector table: SP, Reset, NMI, HardFault (rest default). */
__attribute__((section(".vectors"), used))
const uint32_t g_vectors[] = {
    (uint32_t)&_estack,            /* initial SP */
    (uint32_t)reset_handler,       /* reset (thumb bit already set by compiler) */
    (uint32_t)default_handler,     /* NMI */
    (uint32_t)default_handler,     /* HardFault */
};

static inline void short_delay(volatile uint32_t n) { while (n--) { __asm__ volatile(""); } }

void reset_handler(void)
{
    /* enable the GPIO peripheral clock (off at reset) */
    REG(CLKENSET0) = 1u;
    short_delay(100);
    /* DIO24 as GPIO output (PORTCFG=0, INPEN=0 => reset value 0 already does this) */
    REG(IOC24)      = 0u;
    REG(GPIO_DOESET) = DIO24_BIT;    /* enable output driver */
    REG(GPIO_DOUTCLR) = DIO24_BIT;   /* start low */

    /* ALIVE heartbeat: 20 fast DIO24 pulses so GP10 shows the app launched +
       GPIO works + wiring OK, independent of the counter loop below. */
    for (int k = 0; k < 20; k++) {
        REG(GPIO_DOUTSET) = DIO24_BIT; short_delay(300);
        REG(GPIO_DOUTCLR) = DIO24_BIT; short_delay(300);
    }

    EXPECT = LOOP_N;
    DONE   = 0;
    RUNS   = 0;

    for (;;) {
        volatile uint32_t i;         /* volatile => real loads/stores, glitchable */
        uint32_t cnt = 0;

        REG(GPIO_DOUTSET) = DIO24_BIT;   /* === TRIGGER high, right before the loop === */
        for (i = 0; i < LOOP_N; i++) {
            cnt++;
        }
        REG(GPIO_DOUTCLR) = DIO24_BIT;   /* trigger low */

        RESULT = cnt;                    /* == LOOP_N unless a glitch corrupted it */
        DONE   = 0xC0FFEEu;
        RUNS   = RUNS + 1u;

        short_delay(80000);              /* gap so SWD can sample a stable RESULT */
    }
}

/* charapp.c — CCStudio port of charapp.c for CC2340R5 glitch characterization.
 *
 * Origin: artifacts/charapp.c (standalone bare-metal GCC build).
 *
 * Pin setup is handled entirely by SysConfig + Board_init(): empty.syscfg
 * exposes DIO24 as CONFIG_GPIO_CHARAPP with
 *   GPIO_CFG_OUTPUT_INTERNAL | GPIO_CFG_OUT_STR_HIGH | GPIO_CFG_OUT_LOW
 * so by the time we reach mainThread() the IOC/DOE/DOUT bits for DIO24 are
 * already set, pin is low, and the output driver is in high-drive mode
 * (sharper edges for the glitch rig's trigger).
 *
 * We still write DOUTSET/DOUTCLR directly in the hot loop — GPIO_write()
 * would add a function call and a config-table lookup per pulse, and this
 * code only exists to give the glitch rig a cycle-deterministic edge.
 *
 * Trigger pin: DIO24 (goes to Pico GP10 on the glitch rig).
 *
 * Fixed SRAM result block (read these over AHB-AP on the unlocked part):
 *   0x20001000 RESULT   last loop's count
 *   0x20001004 DONE     0xC0FFEE once a loop has completed
 *   0x20001008 EXPECT   the expected count (== LOOP_N)
 *   0x2000100C RUNS     number of completed loops (increments forever)
 */

#include <stdint.h>
#include <stddef.h>
#include <ti/drivers/GPIO.h>
#include <ti/devices/DeviceFamily.h>
#include DeviceFamily_constructPath(inc/hw_types.h)    
#include DeviceFamily_constructPath(inc/hw_memmap.h)   
#include DeviceFamily_constructPath(inc/hw_gpio.h) 

#define GPIO_DOUTSET HWREG(GPIO_BASE + GPIO_O_DOUTSET31_0)
#define GPIO_DOUTCLR HWREG(GPIO_BASE + GPIO_O_DOUTCLR31_0)
#define TRIGGER_DIO  24
#define TRIGGER_MASK (1u << TRIGGER_DIO)

/* Result block pinned to SRAM 0x20001000 by lpf3_nortos.cmd (.result_block
   section, type = NOINIT so the C runtime does not zero it at startup).
   The debugger can watch g_result or any of its fields by name. */
typedef struct {
    volatile uint32_t result;    /* +0x00  last loop's count */
    volatile uint32_t done;      /* +0x04  0xC0FFEE once a loop has completed */
    volatile uint32_t expect;    /* +0x08  expected count (== LOOP_N) */
    volatile uint32_t runs;      /* +0x0C  number of completed loops */
    volatile uint32_t test;      /* +0x10  scratch field for debug visibility */
} result_block_t;

__attribute__((section(".result_block"), used))
result_block_t g_result;

#define RESULT  (g_result.result)
#define DONE    (g_result.done)
#define EXPECT  (g_result.expect)
#define RUNS    (g_result.runs)
#define TEST    (g_result.test)

#define LOOP_N  5000u                    /* expected count; loop ~0.7 ms @48 MHz */

static inline void short_delay(volatile uint32_t n)
{
    while (n--) { __asm__ volatile("nop"); }
}

void *mainThread(void *arg0)
{
    (void)arg0;

    TEST = 20;

    /* ALIVE heartbeat: 20 fast DIO24 pulses so the Pico sees the app launched +
       GPIO works + wiring is OK, independent of the counter loop below. */
    // for (int k = 0; k < 20; k++) {
    //     GPIO_DOUTSET = TRIGGER_MASK; short_delay(300);
    //     GPIO_DOUTCLR = TRIGGER_MASK; short_delay(300);
    // }

    EXPECT = LOOP_N;
    DONE   = 0;
    RUNS   = 0;

    for (;;) {
        volatile uint32_t i;             /* volatile => real loads/stores, glitchable */
        uint32_t cnt = 0;

        GPIO_DOUTSET = TRIGGER_MASK;   /* === TRIGGER high, right before the loop === */
        for (i = 0; i < LOOP_N; i++) 
        {
            cnt++;
        }
        GPIO_DOUTCLR = TRIGGER_MASK;   /* trigger low */

        RESULT = cnt;                    /* == LOOP_N unless a glitch corrupted it */
        DONE   = 0xC0FFEEu;
        RUNS   = RUNS + 1u;

        short_delay(10000000);              /* gap so SWD can sample a stable RESULT */
    }

    return NULL;
}

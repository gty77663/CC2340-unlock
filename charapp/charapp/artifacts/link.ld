/* Minimal CC2340R5 bare-metal layout: vectors at 0x0, code in MAIN flash. */
MEMORY
{
  FLASH (rx) : ORIGIN = 0x00000000, LENGTH = 512K
  RAM  (rwx) : ORIGIN = 0x20000000, LENGTH = 36K
}

/* Stack top kept safely inside SRAM (ccfg_tool's known-good stub used this),
   in case the part is 32K and 0x20009000 bus-faults the first push. */
_estack = 0x20007F00;

SECTIONS
{
  .vectors 0x00000000 : { KEEP(*(.vectors)) } > FLASH
  .text : {
    *(.text*)
    *(.rodata*)
  } > FLASH
  /* No .data/.bss: the app uses fixed absolute SRAM addresses via volatile
     pointers, so no startup copy/zero is required. */
  /DISCARD/ : { *(.ARM.exidx*) *(.comment) }
}

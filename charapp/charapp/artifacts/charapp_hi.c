#include <stdint.h>
#define REG(a) (*(volatile uint32_t*)(a))
#define DIO24_BIT (1u<<24)
extern uint32_t _estack;
void reset_handler(void);
void default_handler(void){for(;;){}}
__attribute__((section(".vectors"),used))
const uint32_t g_vectors[]={(uint32_t)&_estack,(uint32_t)reset_handler,
                            (uint32_t)default_handler,(uint32_t)default_handler};
void reset_handler(void){
  REG(0x40020014)=1u;                 // CLKENSET0: GPIO clock
  for(volatile int i=0;i<200;i++);
  REG(0x40003160)=0u;                 // IOC24 = GPIO output
  REG(0x40023510)=DIO24_BIT;          // DOESET bit24
  REG(0x40023210)=DIO24_BIT;          // DOUTSET bit24 -> HIGH
  for(;;){ REG(0x40023210)=DIO24_BIT; }   // keep setting high
}

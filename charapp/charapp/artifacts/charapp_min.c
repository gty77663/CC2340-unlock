#include <stdint.h>
#define REG(a) (*(volatile uint32_t*)(a))
#define CLKENSET0   0x40020014u
#define IOC24       0x40003160u
#define GPIO_DOESET 0x40023510u
#define GPIO_DOUTSET 0x40023210u
#define GPIO_DOUTCLR 0x40023220u
#define DIO24_BIT   (1u<<24)
extern uint32_t _estack;
void reset_handler(void);
void default_handler(void){for(;;){}}
__attribute__((section(".vectors"),used))
const uint32_t g_vectors[]={(uint32_t)&_estack,(uint32_t)reset_handler,
                            (uint32_t)default_handler,(uint32_t)default_handler};
static inline void d(volatile uint32_t n){while(n--){__asm__ volatile("");}}
void reset_handler(void){
  REG(CLKENSET0)=1u; d(100);
  REG(IOC24)=0u;
  REG(GPIO_DOESET)=DIO24_BIT;
  for(;;){ REG(GPIO_DOUTSET)=DIO24_BIT; d(50000); REG(GPIO_DOUTCLR)=DIO24_BIT; d(50000); }
}

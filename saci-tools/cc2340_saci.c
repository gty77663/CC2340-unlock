/* cc2340_saci.c  -  open-source TI CC2340 SACI (Secure-AP Command Interface) client
 *
 * Talks to a password-/debug-locked CC2340 over SWD via a SEGGER J-Link, using
 * ONLY documented J-Link DLL CoreSight primitives. No TI/SEGGER closed flow is
 * reused except one JLINKARM_Connect() call, which performs the chip's SEC-AP
 * reset that arms the DSSM mailbox (the one step not yet reimplemented openly).
 *
 * Reverse-engineering result (this file is the proof it works):
 *   - SEC-AP = APSEL 2 (DP SELECT = 0x02000000 for bank 0).
 *   - The SACI/DSSM mailbox is FOUR DIRECT AP registers in bank 0:
 *         AP reg0 = TXD    (host writes command/parameter words)
 *         AP reg1 = TXCTL  (bit0 TXD_FULL, bit1 CMD_START)
 *         AP reg2 = RXD    (host reads response words)
 *         AP reg3 = RXCTL  (bit0 RXD_FULL, bit2 CMD_WORKING, bit3 CMD_ERROR)
 *     (There is NO address-latch indirection; the 0x50000000/0x50000020 the
 *      SEGGER DLL uses are just its internal addressing for these AP regs.)
 *   - Host protocol per TI GEL cc23xx_dap_saci_util.gel:
 *       send word  : wait TXD_FULL=0; TXCTL=CMD_START(first word) else 0; TXD=word
 *       read word  : wait RXD_FULL=1; read RXD
 *     First response word: [7:0]=cmdId [15:8]=seq [23:16]=result [31:24]=dataWordCount
 *
 * Build: JLINK_SDK=/opt/SEGGER/JLink_V998 \
 *            gcc -o cc2340_saci cc2340_saci.c -L"$JLINK_SDK" -ljlinkarm \
 *            -Wl,-rpath,"$JLINK_SDK"
 * Run:   ./cc2340_saci
 */
#include <stdio.h>
#include <stdint.h>
#include <string.h>
typedef uint32_t U32;
extern int  JLINKARM_Open(void);
extern void JLINKARM_Close(void);
extern int  JLINKARM_ExecCommand(const char*,char*,int);
extern int  JLINKARM_TIF_Select(int);
extern void JLINKARM_SetSpeed(unsigned);
extern int  JLINKARM_Connect(void);
extern int  JLINKARM_CORESIGHT_Configure(const char*);
extern int  JLINKARM_CORESIGHT_ReadAPDPReg(int reg,int apndp,U32* p);
extern int  JLINKARM_CORESIGHT_WriteAPDPReg(int reg,int apndp,U32 data);

/* DP/AP helpers (apndp: 0=DP, 1=AP) */
static U32  rd(int reg,int ap){U32 v=0;JLINKARM_CORESIGHT_ReadAPDPReg(reg,ap,&v);return v;}
static void wr(int reg,int ap,U32 d){JLINKARM_CORESIGHT_WriteAPDPReg(reg,ap,d);}
#define SEC_AP_SEL   0x02000000u          /* DP SELECT: APSEL 2, bank 0 */
#define DP_SELECT    2
#define DP_CTRLSTAT  1
/* mailbox AP register indices */
#define TXD   0
#define TXCTL 1
#define RXD   2
#define RXCTL 3
#define TXD_FULL 1u
#define RXD_FULL 1u
#define CMD_START 2u

static void mb_sel(void){ wr(DP_SELECT,0,SEC_AP_SEL); }
static U32  mb_txctl(void){ return rd(TXCTL,1); }
static U32  mb_rxctl(void){ return rd(RXCTL,1); }
static void mb_send(U32 word,int first){
    int i; for(i=0;i<5000 && (mb_txctl()&TXD_FULL);i++);
    wr(TXCTL,1, first?CMD_START:0);
    wr(TXD,1, word);
}
static U32  mb_recv(void){
    int i; for(i=0;i<50000 && !(mb_rxctl()&RXD_FULL);i++);
    return rd(RXD,1);
}
/* execute a one-word SACI command, return the first response word */
static U32 saci_cmd1(U32 cmdId,U32 cmdSpecific){
    int i;
    mb_send((cmdSpecific<<16)|(cmdId&0xff), 1);
    for(i=0;i<5000 && (mb_txctl()&TXD_FULL);i++);   /* wait consumed */
    return mb_recv();
}

/* SACI_CMD_FLASH_ERASE_CHIP (0x09) - TRM Table 8-21, 2 parameter words:
 *   word0: [7:0]=cmdId 0x09, [16]=retainSelMainSectors (0=full erase)
 *   word1: [31:0]=key 0xB7E3A08F (flash-operation magic; wrong key => INVALID_KEY_PARAM)
 * Runs on the ROM over SEC-AP in the boot window - needs NO AHB-AP, only
 * allowChipErase=ALLOW (AND of FCFG & CCFG). Invalidates CCFG (bootCfg->0) and
 * erases MAIN, so after a power-cycle the part is blank => debug fully open again.
 * This is the ONLY recovery once authorization/allowDebugPort has closed AHB-AP;
 * JLinkExe 'erase' can't work there because it needs AHB-AP to load its RAM flashloader. */
#define ERASE_CHIP_KEY 0xB7E3A08Fu
#define RXCTL_CMD_WORKING 4u
#define RXCTL_CMD_ERROR   8u
static U32 saci_erase_chip(void){
    int i;
    mb_send(0x00000009u, 1);        /* word0: cmdId=0x09, seq=0, retainSelMainSectors=0 */
    mb_send(ERASE_CHIP_KEY, 0);     /* word1: flash operation key */
    for(i=0;i<5000 && (mb_txctl()&TXD_FULL);i++);   /* wait word1 consumed */
    /* Full-chip erase is SLOW (all MAIN sectors + CCFG): the previous code read the
       result before the FSM finished, so it got a stale 0x00 "success". Wait out the
       operation: poll RXCTL until the response word is ready (RXD_FULL) or an error is
       flagged, with a much larger budget. RXCTL: b0 RXD_FULL, b2 CMD_WORKING, b3 CMD_ERROR. */
    for(i=0;i<2000000;i++){
        U32 rc = mb_rxctl();
        if(rc & RXD_FULL) break;                               /* response ready */
        if((rc & RXCTL_CMD_ERROR) && !(rc & RXCTL_CMD_WORKING)) break; /* errored, done */
    }
    return mb_recv();               /* response word0: [23:16]=result, [31:24]=dataWordCount */
}

int main(int argc,char**argv){
    char err[512]; U32 v; int i;
    int do_erase = (argc>1 && !strcmp(argv[1],"erase"));
    int do_run   = (argc>1 && !strcmp(argv[1],"run"));   /* EXIT_SACI_RUN -> launch app */
    if(JLINKARM_Open()){ printf("open failed\n"); return 1; }
    JLINKARM_ExecCommand("device=CC2340R5",err,sizeof err);
    JLINKARM_TIF_Select(1);          /* SWD */
    JLINKARM_SetSpeed(4000);
    printf("Connect (arms SEC-AP mailbox) -> %d\n", JLINKARM_Connect());
    JLINKARM_CORESIGHT_Configure("");
    wr(DP_CTRLSTAT,0,0x50000000);    /* CDBG/CSYS PWRUPREQ */
    for(i=0;i<200;i++) if((rd(DP_CTRLSTAT,0)&0xA0000000)==0xA0000000) break;
    mb_sel();
    for(i=0;i<16 && (mb_rxctl()&RXD_FULL);i++) rd(RXD,1);   /* drain stale */

    v=saci_cmd1(0x01,0);  /* NOP */
    printf("NOP(0x01)               result=0x%02X\n",(v>>16)&0xff);

    v=saci_cmd1(0x03,0);  /* GET_DIE_ID */
    printf("GET_DIE_ID(0x03)        result=0x%02X words=%u : ",(v>>16)&0xff,(v>>24)&0xff);
    if(((v>>24)&0xff)==4){ U32 id[4]; for(i=0;i<4;i++) id[i]=mb_recv();
        printf("%08X%08X%08X%08X\n",id[3],id[2],id[1],id[0]); } else printf("\n");

    v=saci_cmd1(0x04,0);  /* GET_CCFG_USER_REC - needs VALID CCFG */
    printf("GET_CCFG_USER_REC(0x04) result=0x%02X (0x00 => CCFG is VALID)\n",(v>>16)&0xff);
    { int n=(v>>24)&0xff; for(i=0;i<n;i++) mb_recv(); }

    v=saci_cmd1(0x05,0);  /* REQ_PWD_ID */
    { U32 res=(v>>16)&0xff, dwc=(v>>24)&0xff;
      printf("REQ_PWD_ID(0x05)        result=0x%02X words=%u\n",res,dwc);
      if(res==0x00 && dwc==2){ U32 w0=mb_recv(),w1=mb_recv();
          printf("  >>> 64-bit pwdId = 0x%08X%08X (debug is PASSWORD-protected)\n",w1,w0); }
      else if(res==0x00 && dwc==0)
          printf("  debug is OPEN (authorization=0x5A); no password needed\n");
      else if(res==0x86)
          printf("  NOT_ALLOWED: authorization is neither 0xA5 nor 0x5A ->\n"
                 "  DEBUG IS FORBIDDEN. No password exists; only chip-erase can reopen.\n");
    }

    if(do_erase){
        U32 r=saci_erase_chip(), res=(r>>16)&0xff;
        printf("ERASE_CHIP(0x09)        result=0x%02X -> %s\n", res,
            res==0x00 ? "SUCCESS: CCFG invalidated + MAIN erased. POWER-CYCLE the part;"
                        " it is now BLANK/debug-open, JLinkExe erase/flash works again." :
            res==0x86 ? "NOT_ALLOWED: allowChipErase is FORBIDDEN (FCFG&CCFG) or a"
                        " restriction failed - chip-erase recovery is blocked." :
                        "FAIL: bad key (INVALID_KEY_PARAM) or FLASH_FSM_ERROR.");
    } else if(do_run){
        /* SC_BLDR_APP_EXIT_SACI_RUN (0x15): make the ROM leave SACI and launch
         * the application at CCFG.pAppVtor. Needed because the ROM halts in SACI
         * whenever a debug probe is present; this frees the app to free-run. */
        U32 r=saci_cmd1(0x15,0), res=(r>>16)&0xff;
        printf("EXIT_SACI_RUN(0x15)     result=0x%02X -> %s\n", res,
            res==0x00 ? "OK: left SACI; app/bootloader now RUNNING free" :
                        "FAIL (no app? invalid pAppVtor? restriction?)");
    } else {
        printf("\n[i] './cc2340_saci erase' to CHIP-ERASE, 'run' to EXIT SACI and run the app\n");
    }

    JLINKARM_Close();
    return 0;
}

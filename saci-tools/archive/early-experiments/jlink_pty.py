#!/usr/bin/env python3
# jlink_pty.py - drive JLinkExe through a PTY so its interactive unlock/erase dialog
# appears (needs a real terminal). Connect to a locked CC2340R5, answer any mass-erase
# prompt, then probe memory to see if AHB came up. Patient: waits up to 70s.
import pty, os, time, select, serial, sys
try:
    pico=serial.Serial('/dev/ttyACM0',115200,timeout=0.1); time.sleep(0.05)
    pico.reset_input_buffer(); pico.write(b'C'); pico.flush(); pico.close()
except Exception as e: print("pico warn:",e)
time.sleep(0.3)
QUEUE=[b'si SWD\n', b'speed 4000\n', b'device CC2340R5\n', b'connect\n']
pid, fd = pty.fork()
if pid==0:
    os.execvp('JLinkExe', ['JLinkExe']); os._exit(1)
buf=b''; transcript=b''; t0=time.time(); sent_connect=False; answered=set(); idle=0.0; probed=False
def w(s):
    os.write(fd, s); sys.stdout.write("  >>> SENT %r\n"%s); sys.stdout.flush()
while time.time()-t0 < 70:
    r,_,_=select.select([fd],[],[],0.3)
    if r:
        try: d=os.read(fd,4096)
        except OSError: break
        if not d: break
        buf+=d; transcript+=d; idle=0.0
        sys.stdout.write(d.decode(errors='replace')); sys.stdout.flush()
        low=buf.lower()
        for kw in (b'unlock',b'mass eras',b'erase the',b'(y/n)',b'y/n',b'do you want',b'perform',b'unsecure'):
            if kw in low and kw not in answered:
                answered.add(kw); time.sleep(0.2); w(b'y\n'); buf=b''
        if buf.rstrip().endswith(b'J-Link>') and QUEUE:
            time.sleep(0.15); cmd=QUEUE.pop(0); w(cmd)
            if cmd==b'connect\n': sent_connect=True
            buf=b''
        elif sent_connect and not QUEUE and not probed and buf.rstrip().endswith(b'J-Link>'):
            probed=True; time.sleep(0.2); w(b'mem32 0x4E020000 2\n'); w(b'mem32 0x00000000 2\n'); buf=b''
        elif len(buf)>8192: buf=buf[-2048:]
    else:
        idle+=0.3
        if probed and idle>2.5: break
try: os.write(fd,b'\nexit\n')
except Exception: pass
time.sleep(0.4)
try: os.close(fd)
except Exception: pass
open('jlink_pty.log','wb').write(transcript)
print("\n--- transcript saved ---")

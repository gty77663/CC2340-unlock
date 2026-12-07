#!/usr/bin/env python3
# pico_ctl.py - send a command to the Pico glitcher and print its response.
# Commands: v=version I=idle/power-on O=power-off C=power-cycle/POR M=monitor GP10
# Usage: python3 pico_ctl.py <cmd> [read_seconds]
import sys, time, serial
PORT="/dev/ttyACM0"
cmd=sys.argv[1] if len(sys.argv)>1 else "v"
rd=float(sys.argv[2]) if len(sys.argv)>2 else 0.4
s=serial.Serial(PORT,115200,timeout=0.1)
time.sleep(0.05); s.reset_input_buffer()
s.write(cmd.encode()); s.flush()
t0=time.time(); buf=b""
while time.time()-t0<rd:
    d=s.read(64)
    if d: buf+=d
s.close()
print("cmd=%r -> %r"%(cmd, buf.decode(errors="replace").strip()))

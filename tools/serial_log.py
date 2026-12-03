"""Show a serial port's log live and append it, time-stamped, to a file.
Reopens the port if the board resets or USB drops. Ctrl-C to stop.

    python tools/serial_log.py COM3 [live.log]
"""
import re
import sys
import time

import serial

port = sys.argv[1]
out = sys.argv[2] if len(sys.argv) > 2 else "live.log"
ansi = re.compile(r"\x1b\[[0-9;]*m")

with open(out, "a", encoding="utf-8") as log:
    print(f"--- {port} -> {out} (Ctrl-C to stop)", flush=True)
    while True:
        try:
            s = serial.Serial(port, 115200, timeout=0.5)
        except serial.SerialException:
            time.sleep(1)                 # port busy or unplugged: try again
            continue
        buf = b""
        try:
            while True:
                buf += s.read(4096)
                *lines, buf = buf.split(b"\n")
                for ln in lines:
                    raw = ln.decode("utf-8", "replace").rstrip()
                    if not ansi.sub("", raw):
                        continue
                    stamp = time.strftime("%H:%M:%S")
                    print(f"{stamp} {raw}", flush=True)                 # colours kept on screen
                    log.write(f"{stamp} {ansi.sub('', raw)}\n")         # plain text in the file
                    log.flush()
        except (serial.SerialException, OSError):
            print("--- port lost, reopening", flush=True)
            try:
                s.close()
            except Exception:
                pass
            time.sleep(1)

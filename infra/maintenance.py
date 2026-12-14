#!/usr/bin/env python3
"""Turn the listener's maintenance (lockout) mode on or off.

    python infra/maintenance.py on "Updating the server, back in 10 minutes."
    python infra/maintenance.py off
    python infra/maintenance.py status

While on, the listener refuses every login with the message (names in LOCKOUT_ALLOW in
/etc/mc-listener.env still get in) and the server list shows a maintenance MOTD. It takes
effect immediately; no restart. Players already in the game are not kicked.
"""

import shlex
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FLAG = "/var/lib/mc-listener/lockout"


def run(cmd):
    return subprocess.call([sys.executable, os.path.join(HERE, "ssm_run.py"), "listener", "--cmd", cmd])


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("on", "off", "status"):
        raise SystemExit(__doc__)
    if sys.argv[1] == "on":
        msg = " ".join(sys.argv[2:]) or "The server is under maintenance. Please come back a little later."
        # shlex.quote: the message is passed to the shell literally (no $ or backtick expansion).
        return run(f"printf '%s' {shlex.quote(msg)} > {FLAG} && chmod 644 {FLAG} && echo 'maintenance ON: '\"$(cat {FLAG})\"")
    if sys.argv[1] == "off":
        return run(f"rm -f {FLAG} && echo 'maintenance OFF'")
    return run(f"if [ -f {FLAG} ]; then echo 'maintenance ON: '\"$(cat {FLAG})\"; else echo 'maintenance OFF'; fi")


if __name__ == "__main__":
    sys.exit(main())

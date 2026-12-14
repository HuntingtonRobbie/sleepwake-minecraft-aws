#!/bin/bash
# Runs after the server starts (ExecStartPost). Sends each line of
# init-commands.txt (e.g. "op Name", "whitelist add Name") to the console over
# RCON once, then marks it done. Runs in the background so it never delays startup.
MC=/opt/minecraft
[ -f "$MC/init-commands.txt" ] || exit 0
(
  for i in $(seq 1 120); do
    "$MC/mc-cmd" list >/dev/null 2>&1 && break
    sleep 5
  done
  while read -r cmd; do
    [ -n "$cmd" ] && "$MC/mc-cmd" $cmd
  done < "$MC/init-commands.txt"
  mv "$MC/init-commands.txt" "$MC/init-commands.done"
) >> "$MC/init-commands.log" 2>&1 &
exit 0

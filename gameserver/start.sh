#!/bin/bash
# Start Paper with a heap sized to the instance: total RAM minus ~1 GiB for the OS.
set -e
cd /opt/minecraft
total_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
heap_mb=$(( total_mb - 1024 ))
[ "$heap_mb" -lt 1024 ] && heap_mb=1024
exec java -Xms${heap_mb}M -Xmx${heap_mb}M \
  -XX:+UseG1GC -XX:+ParallelRefProcEnabled -XX:MaxGCPauseMillis=200 \
  -XX:+UnlockExperimentalVMOptions -XX:+DisableExplicitGC \
  -XX:G1NewSizePercent=30 -XX:G1MaxNewSizePercent=40 -XX:G1HeapRegionSize=8M \
  -XX:G1ReservePercent=20 -XX:InitiatingHeapOccupancyPercent=15 \
  -jar server.jar --nogui

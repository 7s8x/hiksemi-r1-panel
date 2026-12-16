#!/bin/sh
# Wait briefly for the integrated LCD on boot. Touch is validated on every open by the panel.
set -eu

test "$(cat /sys/class/dmi/id/board_name)" = HS-AFS-R1
attempt=0
while [ "$attempt" -lt 30 ]; do
    if [ -e /dev/fb0 ]; then
        exit 0
    fi
    attempt=$((attempt + 1))
    sleep 1
done
echo 'R1 LCD was not ready within 30 seconds' >&2
exit 1

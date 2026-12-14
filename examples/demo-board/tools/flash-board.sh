#!/bin/sh
# Example flashing helper. FirmwareWriter's autorun starts it at boot; you can also
# run it by hand on the booted system:  /firmware/tools/flash-board.sh /dev/demo-board
set -eu
IMAGE=/firmware/demo-board.bin
PORT=${1:-/dev/demo-board}
if [ ! -e "$PORT" ]; then
    echo "No board found at $PORT. Plug it in and run: $0 $PORT"
    exit 0
fi
echo "Would flash $IMAGE to the board on $PORT"
# e.g.: esptool.py --port "$PORT" write_flash 0x0 "$IMAGE"

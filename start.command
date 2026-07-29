#!/bin/bash
cd "$(dirname "$0")"
./run-bg.sh
echo ""
echo "Server keeps running in the background."
echo "Stop: kill \$(cat \"$(pwd)/cachegrab.pid\")"
read -r -p "Press Enter to close this window… " _

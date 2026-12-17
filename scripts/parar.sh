#!/bin/bash

echo "🛑 Desligando os serviços do Servidor..."

su -c "killall AdGuardHome 2>/dev/null"
su -c "killall caddy 2>/dev/null"
killall ttyd 2>/dev/null
pkill -f node-red 2>/dev/null
pkill -f 9router 2>/dev/null
pkill -f xmeye-watch.py 2>/dev/null
pkill -f cam-hub.py 2>/dev/null
killall go2rtc 2>/dev/null

for s in adguard caddy monitor nodered 9router camera camhub; do
    tmux kill-session -t "$s" 2>/dev/null
done

echo "💤 Servidor totalmente parado."
tmux kill-session -t smalltv 2>/dev/null

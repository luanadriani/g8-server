#!/bin/bash

REPO="/data/data/com.termux/files/home/g8-server"

echo "🚀 Iniciando os serviços do Servidor..."

# 1. AdGuard Home
tmux new-session -d -s adguard
tmux send-keys -t adguard "su" C-m
sleep 1
tmux send-keys -t adguard "cd /data/data/com.termux/files/home/AdGuardHome && SSL_CERT_FILE=/data/data/com.termux/files/home/AdGuardHome/cert.pem ./AdGuardHome" C-m
echo "✅ AdGuard Home iniciado na porta 53/8080."

# 2. Proxy Reverso Caddy
tmux new-session -d -s caddy
tmux send-keys -t caddy "su" C-m
sleep 1
tmux send-keys -t caddy "set -a; . $REPO/.env; set +a; HOME=/data/data/com.termux/files/home SSL_CERT_FILE=/data/data/com.termux/files/usr/etc/tls/cert.pem /data/data/com.termux/files/home/.local/bin/caddy run --config $REPO/config/Caddyfile" C-m
echo "✅ Caddy (Proxy) iniciado na porta 80."

# 3. Monitor de Hardware
tmux new-session -d -s monitor
tmux send-keys -t monitor "ttyd -p 8081 htop" C-m
echo "✅ Monitor Web iniciado na porta 8081."

# 4. Node-RED
tmux new-session -d -s nodered
tmux send-keys -t nodered "node-red" C-m
echo "✅ Node-RED iniciado na porta 1880."

# 5. 9Router
tmux new-session -d -s 9router
tmux send-keys -t 9router "9router" C-m
echo "✅ 9Router iniciado na porta 20128."

# 6. Câmera XMeye
tmux new-session -d -s camera
tmux send-keys -t camera "python3 $REPO/services/xmeye-watch.py" C-m
echo "✅ Câmera XMeye monitorando movimento."

# 7. Hub de Câmeras (go2rtc + WebApp)
tmux new-session -d -s camhub
tmux send-keys -t camhub "python3 $REPO/services/cam-hub.py" C-m
echo "✅ Hub de Câmeras iniciado na porta 8090."

echo "🎉 Todos os serviços iniciados! Use 'tmux ls' para conferir."
tmux new-session -d -s smalltv "python3 ~/g8-server/services/smalltv-push.py"

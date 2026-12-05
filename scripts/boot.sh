#!/data/data/com.termux/files/usr/bin/sh

# 1. Impede que o Android coloque o processador para dormir
termux-wake-lock

# 2. Inicia o servidor SSH
sshd

# 3. Dá 60 segundos para o Tailscale e o Wi-Fi conectarem
sleep 60

# 4. Carrega o "cérebro" do Termux (variáveis de ambiente)
source /data/data/com.termux/files/usr/etc/profile

# 5. Roda o script de forma bruta e salva TUDO que acontecer num arquivo de log
bash /data/data/com.termux/files/home/iniciar.sh > /data/data/com.termux/files/home/log-boot.txt 2>&1

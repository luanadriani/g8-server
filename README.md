# Moto G8 Home Server

Infraestrutura self-hosted rodando em um Moto G8 Power (root + Termux + tmux).

## Serviços gerenciados

| Serviço | Sessão `tmux` | Domínio / Porta |
| --- | --- | --- |
| AdGuard Home | `adguard` | `http://adguard.g8` (`53` / `8080`) |
| Caddy (Reverse Proxy) | `caddy` | Porta `80` |
| ttyd + htop | `monitor` | `http://monitor.g8` (`8081`) |
| Node-RED | `nodered` | `http://automacao.g8` (`1880`) |
| 9Router | `9router` | `http://9router.g8` (`20128`) |
| XMeye Motion Watcher | `camera` | DVRIP `OPSnap` → `/api/dash` |

*(Os fluxos do Node-RED são versionados separadamente via Node-RED Projects em `node-red-automations`.)*

## Estrutura

- `scripts/iniciar.sh` — sobe todas as sessões no `tmux` (linkado em `~/iniciar.sh`)
- `scripts/parar.sh` — encerra processos e sessões do `tmux` (linkado em `~/parar.sh`)
- `scripts/boot.sh` — referência do script de boot (`~/.termux/boot/start-servidor.sh`)
- `config/Caddyfile` — rotas `.g8` do Caddy
- `services/xmeye-watch.py` — monitor de movimento por variação de tamanho JPEG (`OPSnap`)

## Configuração

1. Copie `.env.example` para `.env` e preencha as credenciais da câmera:

    cp .env.example .env
    chmod 600 .env

2. Crie os symlinks na home:

    ln -sf ~/g8-server/scripts/iniciar.sh ~/iniciar.sh
    ln -sf ~/g8-server/scripts/parar.sh ~/parar.sh

3. Inicie o servidor com `~/iniciar.sh` e confira com `tmux ls`.

## Cliente Desktop (Antigravity Sync)

Serviço `systemd` de usuário no Linux (`desktop/`) que coleta status, tarefas e cotas do Antigravity e envia para `http://automacao.g8/api/dash`.

- `desktop/ag-dash-sync.py` — daemon Python (linkado em `~/.local/bin/ag-dash-sync.py`)
- `desktop/ag-dash.service` — unit `systemd` (linkado em `~/.config/systemd/user/ag-dash.service`)
- `desktop/install.sh` — cria os symlinks e ativa o serviço automaticamente

Para instalar em uma máquina Linux:

    ./desktop/install.sh

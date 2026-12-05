#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p ~/.local/bin ~/.config/systemd/user
ln -sf "$DIR/ag-dash-sync.py" ~/.local/bin/ag-dash-sync.py
ln -sf "$DIR/ag-dash.service" ~/.config/systemd/user/ag-dash.service

systemctl --user daemon-reload
systemctl --user enable --now ag-dash.service
systemctl --user restart ag-dash.service
systemctl --user --no-pager status ag-dash.service

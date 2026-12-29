#!/usr/bin/env bash
# Installa Freesting su Omarchy / Arch. Si può rilanciare senza problemi.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
QUI=$PWD
[ "$EUID" -ne 0 ] || { echo "Lancialo come utente normale, non con sudo."; exit 1; }

echo "==> Pacchetti"
sudo pacman -S --needed python ffmpeg minidlna
# A YouTube serve un motore JavaScript: ne basta uno, il server sceglie quello che parte su questa CPU.
for MOTORE in deno quickjs-ng; do
  sudo pacman -S --needed "$MOTORE" || echo "$MOTORE non installato, proseguo."
done

# Passaggio dal vecchio nome del progetto (pannello-tv): si tengono configurazione e video scaricati.
VECCHI=~/.config/systemd/user/pannello-tv
if [ -f "$VECCHI.service" ]; then
  echo "==> Sostituisco la versione chiamata pannello-tv"
  VECCHIA_CARTELLA=$(sed -n 's/^ExecStart=.* "\(.*\)\/server.py"$/\1/p' "$VECCHI.service")
  [ -f config.json ] || cp "$VECCHIA_CARTELLA/config.json" config.json 2>/dev/null || true
  systemctl --user disable --now pannello-tv pannello-tv-dlna 2>/dev/null || true
  rm -f "$VECCHI.service" "$VECCHI-dlna.service"
  BASE="${XDG_CACHE_HOME:-$HOME/.cache}"
  [ -e "$BASE/freesting" ] || mv "$BASE/pannello-tv" "$BASE/freesting" 2>/dev/null || true
fi

echo "==> yt-dlp e segno"
python -m venv .venv
.venv/bin/pip install -qU "yt-dlp[default]" segno   # segno disegna il codice QR

if [ ! -f config.json ]; then
  read -rp "Città per il meteo [Roma]: " CITTA
  CITTA="${CITTA:-Roma}" python - <<'EOF'
import json, os
c = json.load(open("config.esempio.json"))
c["citta"] = os.environ["CITTA"]
json.dump(c, open("config.json", "w"), indent=2, ensure_ascii=False)
EOF
fi
PORTA=$(python -c 'import json; print(json.load(open("config.json"))["porta"])')

echo "==> Avvio automatico"
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/freesting.service <<EOF
[Unit]
Description=Freesting

[Service]
ExecStart="$QUI/.venv/bin/python" "$QUI/server.py"
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

echo "==> AllShare (DLNA)"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/freesting"
mkdir -p "$CACHE/video" "$CACHE/dlna"
cat > "$CACHE/minidlna.conf" <<EOF
port=8200
friendly_name=Freesting
media_dir=V,$CACHE/video
media_dir=V,$QUI/static
db_dir=$CACHE/dlna
log_dir=$CACHE/dlna
root_container=B
inotify=yes
EOF
cat > ~/.config/systemd/user/freesting-dlna.service <<EOF
[Unit]
Description=Freesting - AllShare/DLNA

[Service]
ExecStart=/usr/bin/minidlnad -S -r -f "$CACHE/minidlna.conf" -P "$CACHE/dlna/minidlna.pid"
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable freesting freesting-dlna
systemctl --user restart freesting freesting-dlna
sudo loginctl enable-linger "$USER"

SCHEDA=$(ip -4 route show default | awk '{for (i=1; i<NF; i++) if ($i == "dev") {print $(i+1); exit}}')
IP=$(ip -4 route get 1.1.1.1 | awk '{for (i=1; i<NF; i++) if ($i == "src") {print $(i+1); exit}}')
RETE=$(ip -4 route show dev "$SCHEDA" scope link | awk '$1 ~ /\// {print $1; exit}')
if command -v ufw >/dev/null && [ -n "$RETE" ]; then
  echo "==> Firewall: apro le porte $PORTA, 8200, 1900 e 8201 (AllShare) solo per $RETE"
  sudo ufw allow from "$RETE" to any port "$PORTA" proto tcp
  sudo ufw allow from "$RETE" to any port 8200 proto tcp
  sudo ufw allow from "$RETE" to any port 1900 proto udp
  sudo ufw allow from "$RETE" to any port 8201 proto udp   # risposte della TV quando la cerchiamo
fi

if [ ! -f /etc/systemd/logind.conf.d/pannello-tv.conf ] && [ ! -f /etc/systemd/logind.conf.d/freesting.conf ]; then
read -rp "Tenere acceso il PC anche con lo schermo chiuso? [s/N] " RISPOSTA
if [[ "$RISPOSTA" == [sS]* ]]; then
  sudo mkdir -p /etc/systemd/logind.conf.d
  printf '[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\n' |
    sudo tee /etc/systemd/logind.conf.d/freesting.conf >/dev/null
  echo "Attivo dal prossimo riavvio."
fi
fi

echo
echo "Fatto. Da telefono o TV apri:  http://$IP:$PORTA"

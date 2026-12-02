#!/usr/bin/env bash
# Installe la passerelle Xtream des radios (pour Octo+ et autres lecteurs IPTV) sur le Pi,
# derrière Caddy. À lancer depuis le Mac, dans le dossier du projet :
#
#   bash relay/xtream-sur-pi.sh
#
#   1. copie relay/xtream-radios.py dans ~/onde-relais/ ;
#   2. crée un mot de passe secret (~/onde-relais/.xtream) et un service systemd utilisateur
#      (192.168.1.18:8496, réseau local seulement) ;
#   3. ajoute à ~/frenchio/Caddyfile les chemins Xtream (/player_api.php, /get.php, /xmltv.php,
#      /radios/…, /live/radios/…) — sauvegarde préalable — puis recharge Caddy ;
#   4. vérifie l'accès public et affiche les identifiants à saisir dans Octo+.
set -euo pipefail

PI="bastien@192.168.1.18"
LAN_IP="192.168.1.18"
PORT=8496
USER_XT="radios"
DOMAIN="bastien-mediaflow.duckdns.org"
cd "$(dirname "$0")"

echo "→ Copie de la passerelle"
ssh "$PI" 'mkdir -p ~/onde-relais ~/.config/systemd/user'
scp -q xtream-radios.py "$PI:onde-relais/xtream-radios.py"
SECRET=$(ssh "$PI" 'f=~/onde-relais/.xtream; [ -s $f ] || head -c 12 /dev/urandom | od -An -tx1 | tr -d " \n" > $f; cat $f')

echo "→ Service systemd"
ssh "$PI" "ss -ltn | grep -q ':$PORT ' && ! systemctl --user is-active -q xtream-radios && { echo '  port $PORT déjà pris'; exit 1; } || true"
ssh "$PI" "cat > ~/.config/systemd/user/xtream-radios.service" <<EOF
[Unit]
Description=Passerelle Xtream des radios (Octo+)
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 -I %h/onde-relais/xtream-radios.py $PORT
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
ssh "$PI" "systemctl --user daemon-reload && systemctl --user enable -q xtream-radios && systemctl --user restart xtream-radios && sleep 4 && curl -sf $LAN_IP:$PORT/health && echo"

echo "→ Route Caddy"
ssh "$PI" "grep -q 'xtream' ~/frenchio/Caddyfile" && echo "  route déjà présente" || {
  ssh "$PI" "cp ~/frenchio/Caddyfile ~/frenchio/Caddyfile.avant-xtream.\$(date +%Y%m%d-%H%M%S)"
  ssh "$PI" "python3 - ~/frenchio/Caddyfile '$USER_XT' '$LAN_IP:$PORT'" <<'PY'
import sys
path, user, upstream = sys.argv[1:4]
s = open(path).read()
marker = "\t# AIOStreams (serveur Jellyfin pour Odin), tout le reste du domaine"
block = (f"\t# Passerelle Xtream des radios (Octo+) — mot de passe dans ~/onde-relais/.xtream\n"
         f"\t@xtream path /player_api.php /get.php /xmltv.php /{user}/* /live/{user}/*\n"
         f"\thandle @xtream {{\n\t\treverse_proxy {upstream}\n\t}}\n")
assert marker in s, "repère introuvable dans le Caddyfile"
open(path, "w").write(s.replace(marker, block + marker, 1))
PY
  ssh "$PI" 'docker exec caddy-reverse-proxy caddy reload --config /etc/caddy/Caddyfile >/dev/null 2>&1 || docker restart caddy-reverse-proxy >/dev/null'
}

sleep 2
if curl -sf "https://$DOMAIN/player_api.php?username=$USER_XT&password=$SECRET" | grep -q '"auth": 1'; then
  echo
  echo "✅ Passerelle en ligne. Dans Octo+ → Liste de lecture M3u, collez :"
  echo
  echo "   https://$DOMAIN/radios.m3u?username=$USER_XT&password=$SECRET"
  echo
else
  echo "⚠️  Pas de réponse sur https://$DOMAIN/player_api.php — vérifiez Caddy (docker logs caddy-reverse-proxy)."
fi

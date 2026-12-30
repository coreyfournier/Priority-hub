#!/bin/sh
# Sets up this Linux PC as the NAS's GPU worker that sleeps when idle and wakes on LAN.
# Run once from this folder:  sudo sh install-linux.sh [idle minutes, default 20]
#
# It:
#  1. creates the state folder the agent (in Docker, user 65534) and the sleep helper share
#  2. installs two systemd services: notesearch-sleep-when-idle (runs sleep-when-idle.sh) and notesearch-wol
#     (turns wake-on-LAN on for the wired network card at every boot; most drivers forget it)
#  3. prints the network-card address and broadcast address to enter on the NAS's System page
# Then start the agent:  docker compose up -d   (needs .env with AGENT_TOKEN and ENRICHER_URL, see compose.yaml)
set -e
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
IDLE=${1:-20}
HERE=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$HERE/state"
chown 65534:65534 "$HERE/state"
chmod 0775 "$HERE/state"

IFACE=$(ip -o route get 1.1.1.1 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p')
[ -n "$IFACE" ] || { echo "no network connection found"; exit 1; }
case "$IFACE" in wl*) echo "WARNING: $IFACE is Wi-Fi; wake-on-LAN needs a wired connection";; esac
command -v ethtool >/dev/null || { echo "installing ethtool"; apt-get install -y ethtool >/dev/null 2>&1 || true; }

cat > /etc/systemd/system/notesearch-wol.service <<EOF
[Unit]
Description=Wake-on-LAN for the NoteSearch GPU worker
After=network-online.target
[Service]
Type=oneshot
ExecStart=$(command -v ethtool || echo /usr/sbin/ethtool) -s $IFACE wol g
[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/notesearch-sleep-when-idle.service <<EOF
[Unit]
Description=Sleep when the NoteSearch agent has had no AI jobs for $IDLE min
[Service]
Environment=STATE_DIR=$HERE/state IDLE_MINUTES=$IDLE
ExecStart=/bin/sh $HERE/sleep-when-idle.sh
Restart=always
[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now notesearch-wol.service notesearch-sleep-when-idle.service
MAC=$(cat "/sys/class/net/$IFACE/address")
BCAST=$(ip -o -4 addr show dev "$IFACE" | sed -n 's/.* brd \([0-9.]*\).*/\1/p' | head -1)
echo
echo "On the NAS: Priority Hub > System > GPU PC > Wake-on-LAN settings:"
echo "  Network-card address: $MAC"
echo "  Broadcast address:    $BCAST"
echo
echo "Also check, once: BIOS/UEFI Wake on LAN on and ErP / deep sleep off; the NVIDIA driver and the NVIDIA"
echo "Container Toolkit are installed (docker run --rm --gpus all ubuntu nvidia-smi should list the card)."
echo "To keep the PC awake while you use it: touch $HERE/state/stay-awake (delete it when done)."

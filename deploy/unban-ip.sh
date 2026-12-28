#!/usr/bin/env bash
set -Eeuo pipefail
if [[ "$EUID" -ne 0 ]]; then echo 'Run with sudo: sudo bash /opt/image-studio/deploy/unban-ip.sh IP' >&2; exit 1; fi
ip="${1:?Supply the IP address to unblock}"
ip="$(python3 -c 'import ipaddress,sys; print(ipaddress.ip_address(sys.argv[1]))' "$ip")"
env STUDIO_DATA=/var/lib/image-studio STUDIO_TEMP=/run/image-studio \
    STUDIO_CHANNEL_KEY_FILE=/etc/image-studio/channel-secrets.key \
    /opt/image-studio/.venv/bin/python /opt/image-studio/serve.py unban-ip --ip "$ip"
if command -v fail2ban-client >/dev/null 2>&1 && fail2ban-client status image-studio-404 >/dev/null 2>&1; then
    fail2ban-client set image-studio-404 unbanip "$ip"
fi
echo 'Application and website firewall bans cleared for this IP.'

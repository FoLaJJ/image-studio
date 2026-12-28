#!/usr/bin/env bash
# Website-only Fail2ban jail. Never change the existing SSH jail or SSH firewall rules.
set -Eeuo pipefail
umask 077
if [[ "$EUID" -ne 0 ]]; then echo 'Run with sudo' >&2; exit 1; fi
stage="$(cd -- "${1:-$(dirname -- "${BASH_SOURCE[0]}")/..}" && pwd)"
if ! command -v fail2ban-client >/dev/null 2>&1 || ! command -v iptables >/dev/null 2>&1; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends fail2ban iptables
fi
command -v iptables >/dev/null
install -d -m 755 /etc/fail2ban/filter.d /etc/fail2ban/jail.d /opt/image-studio/deploy
install -d -m 700 /etc/image-studio
backup="$(mktemp -d /etc/image-studio/scan-guard-backup.XXXXXXXX)"
filter=/etc/fail2ban/filter.d/image-studio-404.conf
jail=/etc/fail2ban/jail.d/image-studio-404.local
for path in "$filter" "$jail"; do
    if test -f "$path"; then cp -p -- "$path" "$backup/${path##*/}"; fi
done
restore() {
    trap - ERR
    for path in "$filter" "$jail"; do
        if test -f "$backup/${path##*/}"; then cp -p -- "$backup/${path##*/}" "$path"; else rm -f -- "$path"; fi
    done
    fail2ban-client reload >/dev/null 2>&1 || true
    echo "Scan guard failed; previous jail configuration restored from $backup" >&2
}
trap restore ERR
install -m 644 "$stage/deploy/image-studio-404.filter.conf" "$filter"
install -m 644 "$stage/deploy/image-studio-404.jail.conf" "$jail"
# Nginx creates the log with the correct ownership when reloading its configuration.
test -f /var/log/nginx/image-studio-security.log
fail2ban-client -t
if systemctl is-active --quiet fail2ban; then fail2ban-client reload; else systemctl start fail2ban; fi
systemctl enable fail2ban >/dev/null
fail2ban-client status image-studio-404
install -m 755 "$stage/deploy/unban-ip.sh" /opt/image-studio/deploy/unban-ip.sh
trap - ERR
echo 'Website scan guard enabled: 11 HTTP 404 responses in 600 seconds permanently ban ports 80/443.'

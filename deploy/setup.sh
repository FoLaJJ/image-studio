#!/usr/bin/env bash
# One-command setup for a dedicated HTTPS domain on Ubuntu/Debian.
set -Eeuo pipefail
umask 077
if [[ "$EUID" -ne 0 ]]; then echo 'Run with sudo: sudo bash deploy/setup.sh' >&2; exit 1; fi
project="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
domain=''
email=''
existing=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) domain="${2:?Missing domain}"; shift 2 ;;
    --email) email="${2:?Missing certificate email}"; shift 2 ;;
    --existing-site) existing=true; shift ;;
    *) echo 'Usage: sudo bash deploy/setup.sh [--domain images.example.com | --existing-site]' >&2; exit 1 ;;
  esac
done
if ! "$existing"; then
  if [[ -z "$domain" && -t 0 ]]; then read -r -p '访问域名 / Domain (e.g. images.example.com): ' domain; fi
  domain="${domain,,}"
  if [[ ! "$domain" =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}$ || "$domain" == *..* || ${#domain} -gt 253 ]]; then
    echo 'Provide a valid domain with --domain. Point its DNS to this server first.' >&2; exit 1
  fi
  if [[ -z "$email" && -t 0 ]]; then read -r -p 'Certificate renewal email: ' email; fi
  if [[ ! "$email" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ || ${#email} -gt 254 ]]; then
    echo 'Provide a valid certificate email with --email.' >&2; exit 1
  fi
fi
if ! "$existing"; then
  for package in certbot python3-certbot-nginx; do
    dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q 'install ok installed' || packages+=("$package")
  done
fi
packages=()
for package in python3-venv nginx curl; do
  dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q 'install ok installed' || packages+=("$package")
done
if [[ ${#packages[@]} -gt 0 ]]; then apt-get update -qq; apt-get install -y --no-install-recommends "${packages[@]}"; fi
if ! "$existing"; then
  site="/etc/nginx/sites-available/image-studio-${domain}.conf"
  enabled="/etc/nginx/sites-enabled/image-studio-${domain}.conf"
  # Never edit or replace another application's virtual host.
  if [[ ! -f "$site" ]] && nginx -T 2>/dev/null | grep -E '^[[:space:]]*server_name[[:space:]]' | grep -F -w -q "$domain"; then
    echo 'This domain already has an Nginx site. Use --existing-site and include the supplied /studio proxy snippet.' >&2; exit 1
  fi
fi
bash "$project/deploy/install.sh" "$project"
if "$existing"; then
  echo 'App installed. Keep your existing HTTPS site and its image-studio snippet. URL: https://YOUR_DOMAIN/studio/'
  exit 0
fi
if [[ ! -f "$site" ]]; then
  install -d -m 755 /etc/nginx/sites-available /etc/nginx/sites-enabled
  cat > "$site" <<EOF
server {
    listen 80;
    server_name $domain;
    include /etc/nginx/snippets/image-studio.conf;
    location / { return 302 /studio/; }
}
EOF
  chmod 644 "$site"
fi
if [[ ! -e "$enabled" ]]; then ln -s "$site" "$enabled"; fi
nginx -t
systemctl reload nginx
if ! certbot --nginx --non-interactive --agree-tos --email "$email" --redirect -d "$domain"; then
  echo 'HTTPS certificate setup failed. Verify DNS and inbound ports 80/443, then rerun with the same domain.' >&2
  exit 1
fi
printf '\nReady: https://%s/studio/\n' "$domain"

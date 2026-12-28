#!/usr/bin/env bash
# Install Image Studio under /opt. The existing HTTPS virtual host includes the proxy snippet.
set -Eeuo pipefail
umask 077
if [[ "$EUID" -ne 0 ]]; then echo 'Run with sudo: sudo bash deploy/install.sh' >&2; exit 1; fi
stage="$(cd -- "${1:-$(dirname -- "${BASH_SOURCE[0]}")/..}" && pwd)"
app=/opt/image-studio
config=/etc/image-studio
unit=/etc/systemd/system/image-studio.service
snippet=/etc/nginx/snippets/image-studio.conf
service=image-studio

for path in core/app.py core/schema.sql serve.py templates/base.html static/studio.css requirements.txt \
            README.md docs/screenshots/login.jpg docs/screenshots/workspace.jpg docs/screenshots/channels.jpg \
            deploy/image-studio.service deploy/image-studio.nginx deploy/install-scan-guard.sh \
            deploy/image-studio-404.filter.conf deploy/image-studio-404.jail.conf deploy/unban-ip.sh; do
    test -f "$stage/$path"
done
exec 9>/run/lock/image-studio-install.lock
flock -n 9
if ! id "$service" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/image-studio --shell /usr/sbin/nologin "$service"
fi
if ! command -v uv >/dev/null 2>&1; then
    install -d -m 755 /usr/local/bin
    architecture="$(dpkg --print-architecture)"
    case "$architecture" in
      amd64) uv_asset=uv-x86_64-unknown-linux-gnu.tar.gz; uv_sha=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9 ;;
      arm64) uv_asset=uv-aarch64-unknown-linux-gnu.tar.gz; uv_sha=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef ;;
      *) echo "Unsupported architecture for secure Python runtime installation: $architecture" >&2; exit 1 ;;
    esac
    uv_archive="$(mktemp /tmp/image-studio-uv.XXXXXXXX.tar.gz)"
    uv_dir="$(mktemp -d /tmp/image-studio-uv.XXXXXXXX)"
    curl -fsSL "https://github.com/astral-sh/uv/releases/download/0.14.0/$uv_asset" -o "$uv_archive"
    printf '%s  %s\n' "$uv_sha" "$uv_archive" | sha256sum -c -
    tar -xzf "$uv_archive" -C "$uv_dir" --strip-components=1
    install -m 755 "$uv_dir/uv" "$uv_dir/uvx" /usr/local/bin/
    rm -rf -- "$uv_dir" "$uv_archive"
fi
export UV_PYTHON_INSTALL_DIR="$app/python"
export UV_CACHE_DIR="$config/uv-cache"
install -d -m 755 "$app" /etc/nginx/snippets
install -d -m 700 -o root -g root "$config"
install -d -m 700 -o "$service" -g "$service" /var/lib/image-studio
if ! test -s "$config/studio.env"; then
    python3 -c 'import secrets; print("STUDIO_SECRET=" + secrets.token_urlsafe(48))' > "$config/studio.env"
fi
if ! test -s "$config/channel-secrets.key"; then
    install -o root -g root -m 600 /dev/null "$config/channel-secrets.key"
    python3 -c 'import os; p="/etc/image-studio/channel-secrets.key"; f=os.open(p,os.O_WRONLY|os.O_TRUNC); os.write(f,os.urandom(32)); os.close(f)'
fi
test "$(wc -c < "$config/channel-secrets.key")" -eq 32
chmod 600 "$config/studio.env"
chmod 640 "$config/channel-secrets.key"
chown root:root "$config/studio.env"
chown root:"$service" "$config/channel-secrets.key" "$config"
chmod 750 "$config"
chown root:root "$config/studio.env" "$app"
chmod 755 "$app"

previously_running=false
if systemctl is-active --quiet "$service"; then previously_running=true; fi
backup="$(mktemp -d "$config/release-backup.XXXXXXXX")"
if test -f "$config/studio.env"; then
    cp -p -- "$config/studio.env" "$backup/studio.env"
    chmod 600 "$backup/studio.env"
fi
if test -s /var/lib/image-studio/studio.sqlite3; then
    python3 -c 'import sqlite3,sys; source=sqlite3.connect(sys.argv[1],timeout=30); target=sqlite3.connect(sys.argv[2]); source.backup(target); target.close(); source.close()' \
        /var/lib/image-studio/studio.sqlite3 "$backup/studio.sqlite3"
    chmod 600 "$backup/studio.sqlite3"
fi
release=(core templates static docs serve.py requirements.txt README.md)
for entry in "${release[@]}"; do
    if test -e "$app/$entry"; then cp -a -- "$app/$entry" "$backup/$entry"; fi
done
if test -f "$unit"; then cp -p -- "$unit" "$backup/unit"; fi
if test -f "$snippet"; then cp -p -- "$snippet" "$backup/snippet"; fi
rollback() {
    trap - ERR
    echo "Installation failed. Restoring files from $backup" >&2
    systemctl stop "$service" || true
    for entry in "${release[@]}"; do
        rm -rf -- "$app/$entry"
        if test -e "$backup/$entry"; then cp -a -- "$backup/$entry" "$app/$entry"; fi
    done
    if test -d "$backup/.venv"; then
        if test -d "$app/.venv"; then mv -- "$app/.venv" "$backup/failed-venv"; fi
        mv -- "$backup/.venv" "$app/.venv"
    elif test -d "$app/.venv"; then
        mv -- "$app/.venv" "$backup/failed-venv"
    fi
    if test -f "$backup/unit"; then cp -p -- "$backup/unit" "$unit"; else rm -f -- "$unit"; fi
    if test -f "$backup/snippet"; then cp -p -- "$backup/snippet" "$snippet"; else rm -f -- "$snippet"; fi
    if test -f "$backup/studio.env"; then
        install -o root -g root -m 600 "$backup/studio.env" "$config/studio.env"
    fi
    if test -f "$backup/studio.sqlite3"; then
        install -o "$service" -g "$service" -m 600 "$backup/studio.sqlite3" /var/lib/image-studio/studio.sqlite3
        rm -f /var/lib/image-studio/studio.sqlite3-wal /var/lib/image-studio/studio.sqlite3-shm
    fi
    systemctl daemon-reload
    if "$previously_running"; then systemctl restart "$service"; else systemctl stop "$service" || true; fi
    nginx -t && systemctl reload nginx
}
trap rollback ERR

# Build and verify dependencies before switching the active environment.
next_venv="$app/.venv.next.$$"
trap 'if test -d "${next_venv:-/nonexistent}"; then mv -- "$next_venv" "$config/failed-venv.$(date +%Y%m%d%H%M%S)"; fi; rollback' ERR
uv venv --managed-python --python 3.13 "$next_venv"
uv pip install --python "$next_venv/bin/python" --requirement "$stage/requirements.txt"
uv pip check --python "$next_venv/bin/python"
if test -d "$app/.venv"; then mv -- "$app/.venv" "$backup/.venv"; fi
mv -- "$next_venv" "$app/.venv"
chmod -R a+rX "$app/python" "$app/.venv"
chmod -R go-w "$app/python" "$app/.venv"
trap rollback ERR

# Copy only the runtime files. The database, generated images and secrets live outside this tree.
for directory in core templates static; do
    install -d -m 755 "$app/$directory"
    chown root:root "$app/$directory"
    for source in "$stage/$directory/"*; do
        if test -f "$source"; then install -m 644 "$source" "$app/$directory/${source##*/}"; fi
    done
done
install -d -m 755 "$app/docs/screenshots"
for image in "$stage/docs/screenshots/"*.jpg "$stage/docs/screenshots/"*.png; do
    if test -f "$image"; then install -m 644 "$image" "$app/docs/screenshots/${image##*/}"; fi
done
for file in serve.py requirements.txt README.md; do
    install -m 644 "$stage/$file" "$app/$file"
done
# Encrypt root-owned application and optional Turnstile secrets before service startup.
STUDIO_CHANNEL_KEY_FILE="$config/channel-secrets.key" \
    "$app/.venv/bin/python" "$app/serve.py" protect-secrets \
    --env-file "$config/studio.env" --key-file "$config/channel-secrets.key"
# Runtime data is the only service-writable tree. Source and dependencies belong to root.
chown -R root:root "$app/core" "$app/templates" "$app/static" "$app/docs" "$app/.venv"
chmod -R a+rX "$app/core" "$app/templates" "$app/static" "$app/docs" "$app/.venv"
chmod -R go-w "$app/core" "$app/templates" "$app/static" "$app/docs" "$app/.venv"
chmod -R a+rX "$app/python"
chmod -R go-w "$app/python"
chown root:root "$unit" "$snippet"
chmod 644 "$unit" "$snippet"
install -m 644 "$stage/deploy/image-studio.service" "$unit"
install -m 644 "$stage/deploy/image-studio.nginx" "$snippet"
nginx -t
systemctl daemon-reload
systemctl restart "$service"
if ! curl -fsS --retry 15 --retry-connrefused --retry-delay 1 --max-time 4 \
    http://127.0.0.1:8091/login -o /dev/null; then
    rollback
    exit 1
fi
curl -fsS http://127.0.0.1:8091/static/studio.css -o /dev/null
runuser -u "$service" -- env STUDIO_DATA=/var/lib/image-studio STUDIO_TEMP=/run/image-studio \
    STUDIO_CHANNEL_KEY_FILE=/etc/image-studio/channel-secrets.key \
    "$app/.venv/bin/python" "$app/serve.py" init --email "${STUDIO_ADMIN_EMAIL:-admin@studio.local}" --reveal-password
old_env="$backup/.venv"
if test -d "$old_env"; then
    failed_env="$backup/failed-venv"
    if test -d "$failed_env"; then failed_env="$backup/failed-venv.$(date +%Y%m%d%H%M%S)"; fi
    mv -- "$old_env" "$failed_env"
fi
systemctl reload nginx
systemctl enable "$service" >/dev/null
trap - ERR

# Install the website-only firewall jail after Nginx has created its access log.
bash "$stage/deploy/install-scan-guard.sh" "$stage"
rm -f -- "$backup/studio.sqlite3"
rm -f -- "$backup/studio.env"

# Retire modules from the previous flat installation only after the new service is healthy.
for name in app.py billing.py capabilities.py moderation.py providers.py reports.py storage.py schema.sql; do
    if test -f "$app/$name"; then mv -- "$app/$name" "$backup/$name"; fi
done
printf 'Image Studio installed. Previous files saved in %s\n' "$backup"

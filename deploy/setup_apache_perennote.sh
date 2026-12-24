#!/usr/bin/env bash
# Configure Apache ProxyPass to mount Perennote v1.0.0 (FastAPI/uvicorn) at a
# given URL prefix (default: /internal/perennote).
#
# Replaces legacy mod_wsgi provisioning idempotently. In solo mode, the
# single-worker uvicorn user systemd unit (deploy/perennote-web.service) runs
# the embedded async job runner, replacing deploy/perennote-dispatcher.timer.
#
# Usage:
#   sudo deploy/setup_apache_perennote.sh \
#     --vhost /etc/apache2/sites-available/example.conf \
#     --data-dir /path/to/perennote-data \
#     [--mount /internal/perennote] \
#     [--socket /run/user/1000/perennote/perennote.sock | --loopback http://127.0.0.1:8855] \
#     [--proxy-secret <shared-secret>] \
#     [--render-only]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VHOST_CONF=""
DATA_DIR=""
MOUNT="/internal/perennote"
SOCKET_PATH=""
LOOPBACK_URL=""
PROXY_SECRET=""
RENDER_ONLY=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --vhost) VHOST_CONF="$2"; shift 2 ;;
        --data-dir) DATA_DIR="$2"; shift 2 ;;
        --mount) MOUNT="${2%/}"; shift 2 ;;
        --socket) SOCKET_PATH="$2"; shift 2 ;;
        --loopback) LOOPBACK_URL="${2%/}"; shift 2 ;;
        --proxy-secret) PROXY_SECRET="$2"; shift 2 ;;
        --render-only) RENDER_ONLY=1; shift 1 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done

if [[ "${RENDER_ONLY}" -eq 0 && $EUID -ne 0 ]]; then
    echo "ERROR: Run as root (e.g. sudo deploy/setup_apache_perennote.sh ...)" >&2
    exit 1
fi

if [[ -z "${VHOST_CONF}" ]]; then
    echo "Usage: sudo $0 --vhost <apache-vhost.conf> [--data-dir <perennote-data-dir>] [--mount /internal/perennote] [--socket <uds-path> | --loopback http://127.0.0.1:8855] [--proxy-secret <secret>] [--render-only]" >&2
    exit 2
fi

if [[ -n "${SOCKET_PATH}" && -n "${LOOPBACK_URL}" ]]; then
    echo "ERROR: Specify at most one of --socket or --loopback." >&2
    exit 2
fi

if [[ "${VHOST_CONF}" != */* && -f "/etc/apache2/sites-available/${VHOST_CONF}" ]]; then
    VHOST_CONF="/etc/apache2/sites-available/${VHOST_CONF}"
fi

if [[ ! -f "${VHOST_CONF}" ]]; then
    echo "ERROR: Apache vhost not found: ${VHOST_CONF}" >&2
    exit 1
fi

if [[ -n "${DATA_DIR}" ]]; then
    if [[ ! -d "${DATA_DIR}" ]]; then
        echo "ERROR: Data directory not found: ${DATA_DIR}" >&2
        exit 1
    fi
    DATA_DIR="$(cd "${DATA_DIR}" && pwd -P)"
fi

if [[ -z "${SOCKET_PATH}" && -z "${LOOPBACK_URL}" ]]; then
    if [[ -n "${DATA_DIR}" ]]; then
        SOCKET_PATH="${DATA_DIR}/run/perennote.sock"
    else
        SOCKET_PATH="/run/perennote/perennote.sock"
    fi
fi

if [[ -z "${MOUNT}" ]]; then
    MOUNT="/internal/perennote"
fi

if [[ "${RENDER_ONLY}" -eq 0 ]]; then
    a2enmod proxy proxy_http headers env rewrite >/dev/null

    TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
    BACKUP="${VHOST_CONF}.bak_${TIMESTAMP}"
    cp "${VHOST_CONF}" "${BACKUP}"
    echo "==> Backup saved to: ${BACKUP}"
fi

python3 - "${VHOST_CONF}" "${MOUNT}" "${SOCKET_PATH}" "${LOOPBACK_URL}" "${PROXY_SECRET}" "${RENDER_ONLY}" <<'PYEOF'
from pathlib import Path
import re
import sys

conf_path = Path(sys.argv[1])
mount = sys.argv[2].rstrip("/")
socket_path = sys.argv[3].strip()
loopback_url = sys.argv[4].strip().rstrip("/")
proxy_secret = sys.argv[5].strip()
render_only = sys.argv[6] == "1"

text = conf_path.read_text(encoding="utf-8")

if socket_path:
    proxy_target = f"unix:{socket_path}|http://localhost/"
    reverse_target = "http://localhost/"
else:
    proxy_target = f"{loopback_url}/"
    reverse_target = f"{loopback_url}/"

secret_line = ""
if proxy_secret:
    escaped = proxy_secret.replace("\\", "\\\\").replace('"', '\\"')
    secret_line = f'        RequestHeader set X-Perennote-Proxy-Secret "{escaped}"\n'

block = (
    f"    # --- Perennote web app (ProxyPass) ---\n"
    f"    # Backed by single-worker uvicorn user systemd unit (deploy/perennote-web.service).\n"
    f"    # Its embedded async job runner replaces deploy/perennote-dispatcher.timer.\n"
    f"    RedirectMatch 301 ^{mount}$ {mount}/\n"
    f"    ProxyPreserveHost On\n"
    f"    ProxyPass {mount}/ {proxy_target} flushpackets=on timeout=300\n"
    f"    ProxyPassReverse {mount}/ {reverse_target}\n"
    f"    <Location {mount}/>\n"
    f"        <LimitExcept GET HEAD OPTIONS POST PUT PATCH DELETE>\n"
    f"            Require all denied\n"
    f"        </LimitExcept>\n"
    f"        RequestHeader unset X-Forwarded-User\n"
    f"        RewriteEngine On\n"
    f"        RewriteCond %{{LA-U:REMOTE_USER}} .+\n"
    f"        RewriteRule .* - [E=PERENNOTE_AUTH_USER:%{{LA-U:REMOTE_USER}}]\n"
    f'        RequestHeader set X-Forwarded-User "%{{PERENNOTE_AUTH_USER}}e" env=PERENNOTE_AUTH_USER\n'
    f'        RequestHeader set X-Forwarded-Proto "https" env=HTTPS\n'
    f'        RequestHeader set X-Forwarded-Prefix "{mount}"\n'
    f"{secret_line}"
    f'        Header always set X-Content-Type-Options "nosniff"\n'
    f'        Header always set Referrer-Policy "no-referrer"\n'
    f"        LimitRequestBody 26214400\n"
    f"    </Location>\n"
    f"    # --- End Perennote web app (ProxyPass) ---\n\n"
)

proxy_block_re = re.compile(
    r"[ \t]*# --- Perennote web app \(ProxyPass\) ---.*?# --- End Perennote web app \(ProxyPass\) ---[ \t]*\n*",
    re.DOTALL,
)
legacy_wsgi_re = re.compile(
    r"[ \t]*# --- Perennote web app \(mod_wsgi\) ---.*?</Location>[ \t]*\n*",
    re.DOTALL,
)

if proxy_block_re.search(text):
    updated = proxy_block_re.sub(lambda _m: block, text, count=1)
elif legacy_wsgi_re.search(text):
    updated = legacy_wsgi_re.sub(lambda _m: block, text, count=1)
else:
    anchor = "    # --- OpenID Connect / Google OAuth 2.0 Gatekeeper ---"
    if anchor in text:
        updated = text.replace(anchor, block + anchor, 1)
    elif "</VirtualHost>" in text:
        idx = text.rfind("</VirtualHost>")
        updated = text[:idx] + block + text[idx:]
    else:
        raise SystemExit(f"Could not find insertion point in {conf_path}")

if render_only:
    sys.stdout.write(updated)
else:
    conf_path.write_text(updated, encoding="utf-8")
PYEOF

if [[ "${RENDER_ONLY}" -eq 1 ]]; then
    exit 0
fi

if ! apache2ctl configtest; then
    echo "ERROR: apache2ctl configtest failed; restoring ${BACKUP}" >&2
    cp "${BACKUP}" "${VHOST_CONF}"
    exit 1
fi

systemctl reload apache2
echo "==> Done! Perennote ProxyPass is mounted at ${MOUNT}/"

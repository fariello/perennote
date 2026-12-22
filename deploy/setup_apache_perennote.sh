#!/usr/bin/env bash
# Configure Apache mod_wsgi to mount Perennote at a given URL prefix (default: /internal/perennote).
# Usage:
#   sudo deploy/setup_apache_perennote.sh \
#     --vhost /etc/apache2/sites-available/example.conf \
#     --data-dir /path/to/perennote-data \
#     [--mount /internal/perennote]
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "ERROR: Run as root (e.g. sudo deploy/setup_apache_perennote.sh ...)" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VHOST_CONF=""
DATA_DIR=""
MOUNT="/internal/perennote"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --vhost) VHOST_CONF="$2"; shift 2 ;;
        --data-dir) DATA_DIR="$2"; shift 2 ;;
        --mount) MOUNT="${2%/}"; shift 2 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done

if [[ -z "${VHOST_CONF}" || -z "${DATA_DIR}" ]]; then
    echo "Usage: sudo $0 --vhost <apache-vhost.conf> --data-dir <perennote-data-dir> [--mount /internal/perennote]" >&2
    exit 2
fi

if [[ "${VHOST_CONF}" != */* && -f "/etc/apache2/sites-available/${VHOST_CONF}" ]]; then
    VHOST_CONF="/etc/apache2/sites-available/${VHOST_CONF}"
fi

if [[ ! -f "${VHOST_CONF}" ]]; then
    echo "ERROR: Apache vhost not found: ${VHOST_CONF}" >&2
    exit 1
fi
if [[ ! -d "${DATA_DIR}" ]]; then
    echo "ERROR: Data directory not found: ${DATA_DIR}" >&2
    exit 1
fi
DATA_DIR="$(cd "${DATA_DIR}" && pwd -P)"

OWNER_USER="$(stat -c '%U' "${DATA_DIR}")"
OWNER_GROUP="$(stat -c '%G' "${DATA_DIR}")"
MARKER="# --- Perennote web app (mod_wsgi) ---"

if ! dpkg -s libapache2-mod-wsgi-py3 >/dev/null 2>&1; then
    echo "==> Installing libapache2-mod-wsgi-py3..."
    apt-get update -qq
    apt-get install -y libapache2-mod-wsgi-py3
fi

a2enmod wsgi headers env >/dev/null

if grep -Fq "${MARKER}" "${VHOST_CONF}"; then
    echo "==> Perennote mod_wsgi block already present in ${VHOST_CONF}."
    apache2ctl configtest
    systemctl reload apache2
    exit 0
fi

TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
BACKUP="${VHOST_CONF}.bak_${TIMESTAMP}"
cp "${VHOST_CONF}" "${BACKUP}"
echo "==> Backup saved to: ${BACKUP}"

python3 - "${VHOST_CONF}" "${APP_DIR}" "${DATA_DIR}" "${OWNER_USER}" "${OWNER_GROUP}" "${MOUNT}" <<'PYEOF'
from pathlib import Path
import sys

conf_path = Path(sys.argv[1])
app_dir, data_dir, owner_user, owner_group, mount = sys.argv[2:7]
text = conf_path.read_text(encoding="utf-8")

block = f"""    # --- Perennote web app (mod_wsgi) ---
    RedirectMatch 301 ^{mount}$ {mount}/
    WSGIDaemonProcess perennote user={owner_user} group={owner_group} processes=1 threads=4 python-path={app_dir}
    WSGIScriptAlias {mount} {app_dir}/wsgi.py process-group=perennote application-group=%{{GLOBAL}}
    <Directory {app_dir}>
        <Files wsgi.py>
            Require all granted
        </Files>
    </Directory>
    <Location {mount}/>
        SetEnv PERENNOTE_DATA_DIR {data_dir}
        <LimitExcept GET POST DELETE>
            Require all denied
        </LimitExcept>
        Header always set X-Content-Type-Options "nosniff"
        Header always set Referrer-Policy "no-referrer"
        LimitRequestBody 2097152
    </Location>

"""

anchor = "    # --- OpenID Connect / Google OAuth 2.0 Gatekeeper ---"
if anchor in text:
    updated = text.replace(anchor, block + anchor, 1)
elif "</VirtualHost>" in text:
    idx = text.rfind("</VirtualHost>")
    updated = text[:idx] + block + text[idx:]
else:
    raise SystemExit(f"Could not find insertion point in {conf_path}")

conf_path.write_text(updated, encoding="utf-8")
PYEOF

if ! apache2ctl configtest; then
    echo "ERROR: apache2ctl configtest failed; restoring ${BACKUP}" >&2
    cp "${BACKUP}" "${VHOST_CONF}"
    exit 1
fi

systemctl reload apache2
echo "==> Done! Perennote is mounted at ${MOUNT}/"

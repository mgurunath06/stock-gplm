#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo ./install.sh" >&2
  exit 1
fi

case "$(dpkg --print-architecture)" in
  amd64|arm64) ;;
  *) echo "Unsupported architecture: $(dpkg --print-architecture)" >&2; exit 1 ;;
esac

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
MARKER="/root/.stock-gplm-ntfy-installed"
WATCHDOG_ENV="/etc/stock-gplm/watchdog.env"
FRESH_INSTALL=0
if [[ ! -e "${MARKER}" ]]; then
  FRESH_INSTALL=1
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y ca-certificates curl gnupg debian-keyring debian-archive-keyring apt-transport-https

  install -d -m 0755 /etc/apt/keyrings
  curl -fsSL https://archive.heckel.io/apt/pubkey.txt \
    | gpg --dearmor --yes -o /etc/apt/keyrings/archive.heckel.io.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/archive.heckel.io.gpg] https://archive.heckel.io/apt debian main" \
    > /etc/apt/sources.list.d/archive.heckel.io.list

  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
    > /etc/apt/sources.list.d/caddy-stable.list

  apt-get update
  apt-get install -y ntfy caddy

  systemctl stop ntfy
  install -d -o ntfy -g ntfy -m 0750 \
    /var/lib/ntfy /var/cache/ntfy /var/cache/ntfy/attachments
  install -o root -g ntfy -m 0640 "${SCRIPT_DIR}/server.yml" /etc/ntfy/server.yml
  install -o root -g root -m 0644 "${SCRIPT_DIR}/Caddyfile" /etc/caddy/Caddyfile
fi

random_password() {
  tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 32
  echo
}

add_user() {
  local user="$1"
  local password
  password="$(random_password)"
  printf '%s\n%s\n' "${password}" "${password}" \
    | ntfy --config /etc/ntfy/server.yml user add --role=user "${user}"
}

user_exists() {
  ntfy --config /etc/ntfy/server.yml user list 2>/dev/null \
    | grep -Eq "(^|[[:space:]])${1}([[:space:]]|$)"
}

ensure_user() {
  if ! user_exists "$1"; then
    add_user "$1"
  fi
}

ensure_user pc
ensure_user phone
ensure_user watchdog
ntfy --config /etc/ntfy/server.yml access pc gplm-alerts write-only
ntfy --config /etc/ntfy/server.yml access pc gplm-system write-only
ntfy --config /etc/ntfy/server.yml access pc gplm-heartbeat write-only
ntfy --config /etc/ntfy/server.yml access phone gplm-alerts read-only
ntfy --config /etc/ntfy/server.yml access phone gplm-system read-only
ntfy --config /etc/ntfy/server.yml access watchdog gplm-heartbeat read-only
ntfy --config /etc/ntfy/server.yml access watchdog gplm-system write-only

PC_TOKEN=""
PHONE_TOKEN=""
if [[ "${FRESH_INSTALL}" -eq 1 ]]; then
  PC_TOKEN_OUTPUT="$(ntfy --config /etc/ntfy/server.yml token add pc)"
  PHONE_TOKEN_OUTPUT="$(ntfy --config /etc/ntfy/server.yml token add phone)"
  PC_TOKEN="$(grep -oE 'tk_[A-Za-z0-9]+' <<<"${PC_TOKEN_OUTPUT}" | head -n 1)"
  PHONE_TOKEN="$(grep -oE 'tk_[A-Za-z0-9]+' <<<"${PHONE_TOKEN_OUTPUT}" | head -n 1)"
  if [[ -z "${PC_TOKEN}" || -z "${PHONE_TOKEN}" ]]; then
    echo "Could not parse ntfy publisher tokens; installation stopped." >&2
    exit 1
  fi
fi

WATCHDOG_TOKEN=""
if [[ ! -e "${WATCHDOG_ENV}" ]]; then
  WATCHDOG_TOKEN_OUTPUT="$(ntfy --config /etc/ntfy/server.yml token add watchdog)"
  WATCHDOG_TOKEN="$(grep -oE 'tk_[A-Za-z0-9]+' <<<"${WATCHDOG_TOKEN_OUTPUT}" | head -n 1)"
  if [[ -z "${WATCHDOG_TOKEN}" ]]; then
    echo "Could not parse ntfy watchdog token; installation stopped." >&2
    exit 1
  fi
  install -d -o root -g root -m 0755 /etc/stock-gplm
  umask 077
  printf 'GPLM_NTFY_URL=http://127.0.0.1:2586\nGPLM_NTFY_TOKEN=%s\n' \
    "${WATCHDOG_TOKEN}" > "${WATCHDOG_ENV}"
  chown ubuntu:ubuntu "${WATCHDOG_ENV}"
  chmod 0600 "${WATCHDOG_ENV}"
fi

systemctl enable --now ntfy caddy
touch "${MARKER}"
chmod 0600 "${MARKER}"

if [[ -n "${PC_TOKEN}" ]]; then
  echo
  echo "Save these now; this script will print them only once:"
  echo "PC publisher token: ${PC_TOKEN}"
  echo "Phone reader token: ${PHONE_TOKEN}"
  echo "Server: https://130-210-5-183.sslip.io"
fi
if [[ -n "${WATCHDOG_TOKEN}" ]]; then
  echo "Watchdog token (also stored once in ${WATCHDOG_ENV}): ${WATCHDOG_TOKEN}"
fi
if [[ "${FRESH_INSTALL}" -eq 0 && -z "${WATCHDOG_TOKEN}" ]]; then
  echo "ntfy ACLs and watchdog credentials were already configured; no token was printed."
fi
unset PC_TOKEN PHONE_TOKEN WATCHDOG_TOKEN


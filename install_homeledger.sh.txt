#!/usr/bin/env bash
# HomeLedger installer for Amazon Linux 2023
# Usage: sudo bash install_homeledger.sh {install|status|uninstall}
# Optional: SERVER_NAME=..., BASIC_AUTH_USER=..., SSL_CERT=... SSL_KEY=...
set -euo pipefail

SRC_DIR="/household-finance"
APP_DIR="/opt/homeledger"
DATA_DIR="/var/lib/homeledger"
BACKUP_DIR="/var/backups/homeledger"
SVC_USER="homeledger"
PORT="8765"
UNIT="/etc/systemd/system/homeledger.service"
HTTPD_CONF="/etc/httpd/conf.d/homeledger.conf"
HTPASSWD="/etc/httpd/.homeledger_htpasswd"
CERT_DIR="/etc/pki/homeledger"
TS="$(date +%Y%m%d-%H%M%S)"

log()  { echo -e "\e[32m[+]\e[0m $*"; }
warn() { echo -e "\e[33m[!]\e[0m $*"; }
die()  { echo -e "\e[31m[x]\e[0m $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Run with sudo."

detect_server_name() {
  if [[ -n "${SERVER_NAME:-}" ]]; then echo "$SERVER_NAME"; return; fi
  local tok name=""
  tok=$(curl -s -m 2 -X PUT "http://169.254.169.254/latest/api/token" \
        -H "X-aws-ec2-metadata-token-ttl-seconds: 60" 2>/dev/null || true)
  if [[ -n "$tok" ]]; then
    name=$(curl -s -m 2 -H "X-aws-ec2-metadata-token: $tok" \
           http://169.254.169.254/latest/meta-data/public-hostname 2>/dev/null || true)
    [[ -z "$name" ]] && name=$(curl -s -m 2 -H "X-aws-ec2-metadata-token: $tok" \
           http://169.254.169.254/latest/meta-data/public-ipv4 2>/dev/null || true)
  fi
  echo "${name:-$(hostname -I | awk '{print $1}')}"
}

preflight() {
  log "Preflight checks"
  [[ -f "$SRC_DIR/app.py" ]] || die "$SRC_DIR/app.py not found."
  [[ -d "$SRC_DIR/static" ]] || die "$SRC_DIR/static not found."
  grep -q 'Amazon Linux' /etc/os-release || warn "Not Amazon Linux - continuing anyway."
  if ss -ltnp | grep -q ":$PORT " && ! systemctl is-active --quiet homeledger; then
    ss -ltnp | grep ":$PORT "
    die "Port $PORT is used by another process. Stop it (sudo kill <pid>) and re-run."
  fi
}

install_packages() {
  log "Installing python3.11, httpd, mod_ssl, openssl, rsync, cronie"
  dnf install -y python3.11 httpd mod_ssl openssl rsync cronie >/dev/null
  PY="$(command -v python3.11)" || die "python3.11 not found after install."
  log "Python: $($PY --version)"
}

setup_user_and_files() {
  id "$SVC_USER" &>/dev/null || { log "Creating user $SVC_USER"; \
    useradd --system --home-dir "$APP_DIR" --shell /sbin/nologin "$SVC_USER"; }
  mkdir -p "$DATA_DIR" "$BACKUP_DIR"

  if [[ -d "$APP_DIR" ]]; then
    log "Backing up existing code to $APP_DIR.bak-$TS"
    cp -a "$APP_DIR" "$APP_DIR.bak-$TS"
  fi
  if [[ -f "$DATA_DIR/household.db" ]]; then
    log "Backing up existing database to $BACKUP_DIR/household-$TS.db"
    "$PY" -c "import sqlite3;s=sqlite3.connect('$DATA_DIR/household.db');d=sqlite3.connect('$BACKUP_DIR/household-$TS.db');s.backup(d);d.close()"
  elif [[ -f "$SRC_DIR/data/household.db" ]]; then
    log "Migrating local test database from $SRC_DIR/data/household.db"
    cp -a "$SRC_DIR/data/household.db" "$DATA_DIR/household.db"
  fi

  log "Copying code to $APP_DIR"
  mkdir -p "$APP_DIR"
  rsync -a --delete --exclude 'data/' --exclude '__pycache__/' --exclude '.git/' "$SRC_DIR/" "$APP_DIR/"
  chown -R root:root "$APP_DIR"
  chmod -R u=rwX,go=rX "$APP_DIR"
  chown -R "$SVC_USER:$SVC_USER" "$DATA_DIR" "$BACKUP_DIR"
  chmod 700 "$DATA_DIR"
}

setup_service() {
  log "Writing $UNIT"
  cat > "$UNIT" <<EOF
[Unit]
Description=HomeLedger household finance
After=network.target

[Service]
User=$SVC_USER
Group=$SVC_USER
WorkingDirectory=$APP_DIR
Environment=HOMELEDGER_DB=$DATA_DIR/household.db
Environment=HOMELEDGER_HTTPS=1
ExecStart=$PY $APP_DIR/app.py --host 127.0.0.1 --port $PORT
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$DATA_DIR
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable homeledger >/dev/null 2>&1
  systemctl restart homeledger
  for i in {1..10}; do
    curl -fs "http://127.0.0.1:$PORT/api/status" >/dev/null && break
    sleep 1
  done
  curl -fs "http://127.0.0.1:$PORT/api/status" >/dev/null \
    || { journalctl -u homeledger -n 30 --no-pager; die "App did not start. See log above."; }
  log "App is running on 127.0.0.1:$PORT"
}

setup_cert() {
  if [[ -n "${SSL_CERT:-}" && -n "${SSL_KEY:-}" ]]; then
    [[ -f "$SSL_CERT" && -f "$SSL_KEY" ]] || die "SSL_CERT/SSL_KEY files not found."
    CERT="$SSL_CERT"; KEY="$SSL_KEY"; return
  fi
  CERT="$CERT_DIR/homeledger.crt"; KEY="$CERT_DIR/homeledger.key"
  if [[ ! -f "$CERT" ]]; then
    log "Generating self-signed certificate for $SNAME"
    mkdir -p "$CERT_DIR"
    openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
      -keyout "$KEY" -out "$CERT" -subj "/CN=$SNAME" \
      -addext "subjectAltName=DNS:$SNAME" >/dev/null 2>&1 \
    || openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
      -keyout "$KEY" -out "$CERT" -subj "/CN=$SNAME" >/dev/null 2>&1
    chmod 600 "$KEY"
  fi
}

setup_httpd() {
  local auth_block=""
  if [[ -n "${BASIC_AUTH_USER:-}" ]]; then
    log "Setting Apache password for user '$BASIC_AUTH_USER'"
    if [[ -f "$HTPASSWD" ]]; then htpasswd "$HTPASSWD" "$BASIC_AUTH_USER"
    else htpasswd -c "$HTPASSWD" "$BASIC_AUTH_USER"; fi
    chown root:apache "$HTPASSWD"; chmod 640 "$HTPASSWD"
    auth_block="    <Location />
        AuthType Basic
        AuthName \"HomeLedger\"
        AuthUserFile $HTPASSWD
        Require valid-user
    </Location>"
  fi

  [[ -f "$HTTPD_CONF" ]] && cp -a "$HTTPD_CONF" "$HTTPD_CONF.bak-$TS"
  log "Writing $HTTPD_CONF"
  cat > "$HTTPD_CONF" <<EOF
<VirtualHost *:80>
    ServerName $SNAME
    Redirect permanent / https://$SNAME/
</VirtualHost>

<VirtualHost *:443>
    ServerName $SNAME
    SSLEngine on
    SSLCertificateFile    $CERT
    SSLCertificateKeyFile $KEY

    ProxyPreserveHost On
    ProxyPass        / http://127.0.0.1:$PORT/
    ProxyPassReverse / http://127.0.0.1:$PORT/
    RequestHeader set X-Forwarded-Proto "https"
    Header always set Strict-Transport-Security "max-age=31536000"
$auth_block
</VirtualHost>
EOF

  if command -v getenforce &>/dev/null && [[ "$(getenforce)" == "Enforcing" ]]; then
    log "SELinux enforcing - allowing httpd to proxy"
    setsebool -P httpd_can_network_connect 1
  fi

  if ! apachectl configtest; then
    warn "Apache config test failed - restoring previous config"
    if [[ -f "$HTTPD_CONF.bak-$TS" ]]; then mv "$HTTPD_CONF.bak-$TS" "$HTTPD_CONF"; else rm -f "$HTTPD_CONF"; fi
    die "Fix the error above and re-run."
  fi
  systemctl enable httpd >/dev/null 2>&1
  systemctl restart httpd
  log "Apache running"
}

setup_backup_cron() {
  log "Installing daily database backup (02:30, keeps 14 days)"
  cat > /etc/cron.d/homeledger-backup <<EOF
30 2 * * * $SVC_USER $PY -c "import sqlite3;s=sqlite3.connect('$DATA_DIR/household.db');d=sqlite3.connect('$DATA_DIR/backup.db');s.backup(d);d.close()" && mv $DATA_DIR/backup.db $BACKUP_DIR/household-\$(date +\%F).db
45 2 * * * root find $BACKUP_DIR -name 'household-*.db' -mtime +14 -delete
EOF
  systemctl enable --now crond >/dev/null 2>&1
}

status() {
  echo "--- service ---";   systemctl is-active homeledger || true
  echo "--- httpd ---";     systemctl is-active httpd || true
  echo "--- listeners ---"; ss -ltnp | grep -E ":($PORT|80|443) " || true
  echo "--- app direct ---"; curl -s "http://127.0.0.1:$PORT/api/status" || true; echo
  echo "--- via apache ---"; curl -sk -o /dev/null -w "HTTP %{http_code}\n" https://127.0.0.1/ || true
  echo "--- last app log ---"; journalctl -u homeledger -n 10 --no-pager || true
}

uninstall() {
  warn "Removing service and Apache config. Database in $DATA_DIR is KEPT."
  systemctl disable --now homeledger 2>/dev/null || true
  rm -f "$UNIT" /etc/cron.d/homeledger-backup
  systemctl daemon-reload
  [[ -f "$HTTPD_CONF" ]] && mv "$HTTPD_CONF" "$HTTPD_CONF.removed-$TS"
  apachectl configtest && systemctl reload httpd || true
  log "Done. Code remains in $APP_DIR (delete manually if wanted)."
}

case "${1:-install}" in
  install)
    preflight
    install_packages
    SNAME="$(detect_server_name)"
    log "Server name: $SNAME"
    setup_user_and_files
    setup_service
    setup_cert
    setup_httpd
    setup_backup_cron
    echo; status; echo
    log "Open:  https://$SNAME"
    log "Create both accounts immediately - first visitor sets them up."
    warn "EC2 Security Group: allow inbound 443 and 80 (ideally 'My IP'). Do NOT open $PORT."
    ;;
  status)    status ;;
  uninstall) uninstall ;;
  *) die "Usage: $0 {install|status|uninstall}" ;;
esac
#!/bin/sh
# Backup or restore Zigbee + Apple HomeKit state from GL-MT3000 router
# Usage:
#   ./scripts/backup_zigbee.sh                  # Pulls atomic backup to ./backups/
#   ./scripts/backup_zigbee.sh --restore FILE   # Restores backup archive to router

set -e

ROUTER_HOST="${ROUTER_HOST:-root@192.168.0.2}"
BACKUP_DIR="$(cd "$(dirname "$0")/.." && pwd)/backups"
mkdir -p "$BACKUP_DIR"

if [ "$1" = "--restore" ]; then
    ARCHIVE="$2"
    if [ -z "$ARCHIVE" ] || [ ! -f "$ARCHIVE" ]; then
        echo "Usage: $0 --restore <path/to/zigbee-backup.tar.gz>" >&2
        exit 1
    fi
    echo "Stopping zigbee-homekit on $ROUTER_HOST and restoring $ARCHIVE..."
    cat "$ARCHIVE" | ssh "$ROUTER_HOST" '
        /etc/init.d/zigbee-homekit stop 2>/dev/null || true
        sleep 2
        mkdir -p /root/zigbee-data
        rm -f /root/zigbee-data/zigbee.db-wal /root/zigbee-data/zigbee.db-shm
        tar -xzf - -C /root/zigbee-data
        /etc/init.d/zigbee-homekit start
    '
    echo "Restore complete!"
    exit 0
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
OUT_FILE="$BACKUP_DIR/zigbee-backup-$STAMP.tar.gz"
LATEST_FILE="$BACKUP_DIR/zigbee-backup-latest.tar.gz"

echo "Creating atomic online backup from $ROUTER_HOST..."
ssh "$ROUTER_HOST" '
chroot /root/zigbee-root /usr/bin/python3 -c "
import sqlite3, shutil, os, tarfile
os.makedirs(\"/tmp/zb-backup\", exist_ok=True)
src = sqlite3.connect(\"/data/zigbee.db\")
dst = sqlite3.connect(\"/tmp/zb-backup/zigbee.db\")
src.backup(dst)
dst.close()
src.close()
for fn in (\"devices.json\", \"settings.json\", \"homekit.state\"):
    p = f\"/data/{fn}\"
    if os.path.exists(p):
        shutil.copy2(p, f\"/tmp/zb-backup/{fn}\")
with tarfile.open(\"/tmp/zigbee-backup.tar.gz\", \"w:gz\") as tf:
    for fn in os.listdir(\"/tmp/zb-backup\"):
        tf.add(f\"/tmp/zb-backup/{fn}\", arcname=fn)
shutil.rmtree(\"/tmp/zb-backup\")
" && cat /tmp/zigbee-backup.tar.gz && rm -f /tmp/zigbee-backup.tar.gz
' > "$OUT_FILE"

cp "$OUT_FILE" "$LATEST_FILE"
echo "Saved backup to: $OUT_FILE"
tar -tzvf "$OUT_FILE"

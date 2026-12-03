#!/usr/bin/env bash
# Periodic pull-and-restore worker for Iran Standby (95.38.164.29).
# Pulls authenticated AES-256-GCM snapshots strictly from Arvan Object Storage
# (zero direct network traffic between Iran Standby and Finland Primary).
# Fails closed if WEB_WRITE_FENCED != true (never overwrites an active Iran writer).
set -euo pipefail
umask 077

APP_DIR="${APP_DIR:-/srv/trading-bot/app}"
ENV_FILE="${ENV_FILE:-${APP_DIR}/.env}"
S3_ENV_FILE="${S3_ENV_FILE:-/srv/trading-bot/secrets/arvan_s3.env}"
KEY_FILE="${KEY_FILE:-/srv/trading-bot/secrets/iran_standby.key}"
S3_PREFIX="${S3_PREFIX:-lean-standby-v1}"
STATE_DIR="${STATE_DIR:-/srv/trading-bot/standby-inbox}"
STATE_FILE="${STATE_DIR}/applied-state.json"
UPLOADS_TARGET="${UPLOADS_TARGET:-/srv/trading-bot/uploads}"

mkdir -p "${STATE_DIR}" "${UPLOADS_TARGET}"

TMP_RESTORE="$(mktemp -d "${STATE_DIR}/.restore.XXXXXX")"
trap 'rm -rf "${TMP_RESTORE}"' EXIT

PULL_JSON="$(
  /usr/bin/python3 "${APP_DIR}/scripts/iran_standby_snapshot.py" pull-s3 \
    --s3-env-file "${S3_ENV_FILE}" \
    --key-file "${KEY_FILE}" \
    --output-dir "${TMP_RESTORE}" \
    --prefix "${S3_PREFIX}" \
    --state-file "${STATE_FILE}" \
    --fenced-env-file "${ENV_FILE}"
)"

PULL_STATUS="$(printf '%s' "${PULL_JSON}" | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
SNAP_ID="$(printf '%s' "${PULL_JSON}" | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["snapshot_id"])')"

if [[ "${PULL_STATUS}" == "up_to_date" ]]; then
  exit 0
fi

# Restore verified custom-format PostgreSQL dump atomically into fenced local Iran PostgreSQL
docker exec -i trading_bot_db sh -c 'pg_restore --single-transaction --clean --if-exists --no-owner --no-privileges -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < "${TMP_RESTORE}/db/database.dump"

# Ensure Iran standby trade_number_seq keeps odd parity above global MAX(trade_number)
docker exec trading_bot_app python3 /app/scripts/align_trade_number_sequence.py >/dev/null

# Sync extracted uploads into both host target dir and container /app/uploads volume
if [[ -d "${TMP_RESTORE}/uploads" ]]; then
  rsync -a --delete "${TMP_RESTORE}/uploads/" "${UPLOADS_TARGET}/"
  docker exec trading_bot_app sh -c 'mkdir -p /app/uploads && find /app/uploads -mindepth 1 -delete'
  tar -C "${TMP_RESTORE}/uploads" -cf - . | docker exec -i trading_bot_app tar -C /app/uploads -xf -
fi

/usr/bin/python3 - "${STATE_FILE}" "${SNAP_ID}" <<'PY'
import datetime, json, os, sys, tempfile
from pathlib import Path

state_path = Path(sys.argv[1])
snap_id = sys.argv[2]
payload = (
    json.dumps(
        {
            "last_applied_snapshot_id": snap_id,
            "applied_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        },
        indent=2,
        sort_keys=True,
    )
    + "\n"
).encode("utf-8")
fd, tmp = tempfile.mkstemp(dir=str(state_path.parent), prefix=".applied-state.")
with os.fdopen(fd, "wb") as fh:
    os.fchmod(fh.fileno(), 0o600)
    fh.write(payload)
    fh.flush()
    os.fsync(fh.fileno())
os.replace(tmp, state_path)
PY

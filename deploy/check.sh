#!/bin/bash
set -euo pipefail
source /etc/substore-relay/relay.env
systemctl is-active --quiet substore-relay.service
systemctl is-active --quiet substore-renew.timer
docker compose -f /opt/substore-relay/compose.yaml exec -T gateway nginx -t
curl -fsS --max-time 8 "http://$TAIL_IP:3001/api/tokens" | python3 -c 'import json,sys; assert json.load(sys.stdin)["status"]=="success"'
for path in /api/tokens /download/example /download/collection/example; do
    status=$(curl -sS --max-time 8 -o /dev/null -w '%{http_code}' "https://$PUBLIC_IP:3001$path")
    [[ $status == 403 ]] || { echo "Unexpected status: $status"; exit 1; }
done
echo 'Tailnet API, TLS and public access restrictions passed.'

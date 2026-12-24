#!/bin/sh
set -eu
state=/var/lib/substore-relay
docker run --rm -v "$state/letsencrypt:/etc/letsencrypt" -v "$state/challenge:/challenge" \
    certbot/certbot@sha256:c23159d30afdd9c97960578aa4654f5901de6cae394958f894074dedd55e599d \
    renew --non-interactive --quiet
docker compose -f /opt/substore-relay/compose.yaml exec -T gateway nginx -s reload

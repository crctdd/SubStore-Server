#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ $EUID == 0 && $# == 1 && -f $1 ]] || { echo "Usage: sudo bash deploy/install.sh /path/to/relay.env"; exit 1; }
for tool in docker python3 systemctl ip curl ss; do command -v "$tool" >/dev/null; done
docker compose version >/dev/null
docker info >/dev/null
systemctl is-active --quiet tailscaled
systemctl is-active --quiet docker
validated=$(python3 - "$1" <<'PY'
import ipaddress, pathlib, re, subprocess, sys
values = {}
for line in pathlib.Path(sys.argv[1]).read_text().splitlines():
    if not line or line.startswith('#'):
        continue
    match = re.fullmatch(r'(PUBLIC_IP|TAIL_IP|PORT_FIRST|PORT_LAST)=([0-9.]+)', line)
    if not match or match[1] in values:
        sys.exit('Invalid or duplicate configuration key')
    values[match[1]] = match[2]
if set(values) != {'PUBLIC_IP','TAIL_IP','PORT_FIRST','PORT_LAST'}:
    sys.exit('Missing settings')
public, tail = (ipaddress.IPv4Address(values[key]) for key in ('PUBLIC_IP','TAIL_IP'))
if not public.is_global or public.is_multicast or tail not in ipaddress.ip_network('100.64.0.0/10'):
    sys.exit('Expected a public IPv4 and a Tailscale IPv4')
local = subprocess.check_output(['ip','-o','-4','addr','show'],text=True)
if not all(f'inet {address}/' in local for address in (public,tail)):
    sys.exit('Both addresses must be assigned to local interfaces')
if f'inet {tail}/' not in subprocess.check_output(['ip','-o','-4','addr','show','dev','tailscale0'],text=True):
    sys.exit('TAIL_IP must belong to tailscale0')
first,last = (int(values[key]) for key in ('PORT_FIRST','PORT_LAST'))
if not 20000 <= first <= last <= 65535 or last-first >= 100:
    sys.exit('Choose at most 100 ports within 20000..65535')
ports = {80,3001,13001,13004} | set(range(first,last+1))
for line in subprocess.check_output(['ss','-Hlnpt'],text=True).splitlines():
    if int(line.split()[3].rsplit(':',1)[1]) in ports:
        sys.exit('A required TCP port is already in use')
for key, value in values.items():
    print(f'{key}={value}')
PY
)
state=/var/lib/substore-relay
config=/etc/substore-relay
app=/opt/substore-relay
for path in "$state" "$config" "$app" /run/substore-relay /etc/systemd/system/substore-{relay.service,renew.service,renew.timer}; do
    [[ ! -e "$path" && ! -L "$path" ]] || { echo "Existing installation: $path"; exit 1; }
done
[[ -z $(docker ps -aq --filter label=com.docker.compose.project=substore-relay) ]]
[[ -z $(docker ps -aq --filter label=substore.managed-relay=1) ]]
# Only validated numeric key/value pairs are accepted above.
install -d -m 700 "$state" "$state/data" "$state/letsencrypt" "$state/challenge" "$config" "$app" "$app/deploy"
printf '%s\n' "$validated" > "$config/relay.env"
source "$config/relay.env"
install -m 600 relay.py compose.yaml "$app/"
install -m 700 deploy/renew.sh deploy/check.sh "$app/deploy/"
sed -e "s/@PUBLIC_IP@/$PUBLIC_IP/g" -e "s/@TAIL_IP@/$TAIL_IP/g" deploy/nginx.conf.in > "$config/nginx.conf"
install -m 644 deploy/substore-*.service deploy/substore-renew.timer /etc/systemd/system/
cd "$app"
docker compose config -q
docker compose pull
python3 - <<'PY_IMAGES' | while read -r image; do docker pull "$image"; done
import ast
for item in ast.parse(open("relay.py").read()).body:
    if isinstance(item, ast.Assign) and isinstance(item.targets[0], ast.Name) and item.targets[0].id in ("IMAGE","PINNED_TLS_IMAGE"):
        print(ast.literal_eval(item.value))
PY_IMAGES
cat > "$config/acme.conf" <<NGINX
events {}
http {
    access_log off;
    server {
        listen $PUBLIC_IP:80;
        location ^~ /.well-known/acme-challenge/ { root /challenge; try_files \$uri =404; }
        location / { return 404; }
    }
}
NGINX
bootstrap="substore-acme-$BASHPID"
docker compose run -d --no-deps --rm --name "$bootstrap" -v "$config/acme.conf:/etc/nginx/nginx.conf:ro" gateway
trap 'docker stop "$bootstrap" >/dev/null || true' EXIT
docker run --rm -v "$state/letsencrypt:/etc/letsencrypt" -v "$state/challenge:/challenge" \
    certbot/certbot@sha256:c23159d30afdd9c97960578aa4654f5901de6cae394958f894074dedd55e599d \
    certonly --webroot -w /challenge --non-interactive --agree-tos --register-unsafely-without-email \
    --preferred-profile shortlived --ip-address "$PUBLIC_IP" --cert-name substore-public-ip
docker stop "$bootstrap" >/dev/null
trap - EXIT
docker compose up -d backend
docker compose run --rm --no-deps gateway nginx -t
docker compose up -d gateway
systemctl daemon-reload
systemctl enable --now substore-relay.service substore-renew.timer
curl -fsS --retry 12 --retry-delay 1 --retry-all-errors http://127.0.0.1:13004/health
bash deploy/check.sh

#!/bin/bash
# Build the vendored backend in an isolated work tree without modifying the upstream snapshot.
set -euo pipefail
umask 077
root="$(cd "$(dirname "$0")" && pwd)"
out="${1:?Usage: bash build-upstream.sh /path/to/new-output-directory}"
mkdir "$out"
out="$(cd "$out" && pwd)"
work="$(mktemp -d "${TMPDIR:-/tmp}/substore-build.XXXXXXXX")"
trap 'python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1])" "$work"' EXIT
cp -R "$root/vendor/Sub-Store" "$work/source"
cd "$work/source/backend"
export XDG_CACHE_HOME="$work/cache" XDG_CONFIG_HOME="$work/config" XDG_DATA_HOME="$work/data"
export npm_config_store_dir="$work/store"
# The 2.45.0 lockfile omits the integrity of this GitHub release tarball.
# Verify its published SHA-256, then add SHA-512 integrity only in the temporary copy.
python3 - <<'PY'
import base64, hashlib, pathlib, subprocess
url = 'https://github.com/Delusions6515/shoutrrr-ts/releases/download/v0.2.0/shoutrrr-ts-0.2.0.tgz'
package = subprocess.check_output(['curl', '-fsSL', '--max-time', '45', url])
if hashlib.sha256(package).hexdigest() != 'ef83913b6689edde63333ce7158360f147b977d1bf468272f75aed80e2721b16':
    raise SystemExit('Unexpected shoutrrr-ts release checksum')
digest = base64.b64encode(hashlib.sha512(package).digest()).decode()
lock = pathlib.Path('pnpm-lock.yaml')
source = lock.read_text()
old = 'resolution: {tarball: ' + url + '}'
if source.count(old) != 1:
    raise SystemExit('Unexpected upstream lockfile')
local = 'file:shoutrrr-ts-0.2.0.tgz'
pathlib.Path(local.removeprefix('file:')).write_bytes(package)
manifest = pathlib.Path('package.json')
manifest.write_text(manifest.read_text().replace(url, local))
source = source.replace(old, 'resolution: {integrity: sha512-' + digest + ', tarball: ' + local + '}')
lock.write_text(source.replace(url, local))
PY
pnpm install --frozen-lockfile --ignore-scripts
pnpm bundle:esbuild
node --check dist/sub-store.bundle.js
cp dist/sub-store.bundle.js "$out/"

#!/bin/sh
# First upgrade from a Control whose embedded updater force-removes running lines.
# Run this script from the verified fixed release checkout on the Docker host.
set -eu
version=${1:?usage: upgrade_legacy_control.sh VERSION}
repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd -P)
profiles="$repo_dir/engine/carrier_profiles.json"
[ -f "$profiles" ] || { echo "Carrier profiles are missing from the release checkout" >&2; exit 1; }
control=mdd-sim-gateway-control
owned=$(docker inspect --format '{{ index .Config.Labels "io.mdd-sim-gateway.managed" }}/{{ index .Config.Labels "io.mdd-sim-gateway.component" }}' "$control")
[ "$owned" = true/control ] || { echo "Unrecognized Control container" >&2; exit 1; }
data=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$control")
[ -n "$data" ] && [ -d "$data" ] || { echo "Control data mount is unavailable" >&2; exit 1; }
[ -z "$(docker ps -q --filter label=io.mdd-sim-gateway.component=update-helper)" ] || {
  echo "An update is already running" >&2; exit 1
}
# Use the installed interpreter, but execute both the updater and retirement code
# from this checkout. The helper survives replacement of the installed Control.
image=$(docker inspect --format '{{.Image}}' "$control")
set -- --data /data --version "${version#v}" --repository "${MDD_UPDATE_REPOSITORY:-MddIdd/mdd-sim-gateway}"
if [ -f "$data/update/network.json" ]; then set -- "$@" --network-config /data/update/network.json; fi
helper=$(docker create \
  --label io.mdd-sim-gateway.component=update-helper --label io.mdd-sim-gateway.managed=true \
  --network "${MDD_ENGINE_DIRECT_NETWORK:-mdd-sim-gateway-uplink}" --entrypoint python \
  -v /var/run/docker.sock:/var/run/docker.sock -v "$data:/data" -v "$data:$data" \
  -v "$repo_dir/host:/app/host:ro" -v "$repo_dir/control/app:/app/control/app:ro" \
  -v "$profiles:/app/engine/carrier_profiles.json:ro" \
  -e MDD_DATA=/data -e "MDD_HOST_DATA=$data" -e PYTHONDONTWRITEBYTECODE=1 \
  "$image" /app/host/mdd_container_update.py "$@")
# A stopped helper can be removed. Leave a running update alone if the shell disconnects.
trap 'docker rm "$helper" >/dev/null 2>&1 || true' 0
docker network connect "${MDD_ENGINE_NETWORK:-mdd-sim-gateway-engine}" "$helper"
docker start "$helper" >/dev/null
code=$(docker wait "$helper")
[ "$code" = 0 ] || { docker logs --tail 10 "$helper" >&2; exit 1; }

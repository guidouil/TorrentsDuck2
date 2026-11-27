#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
test "$(id -u)" = 0 || { echo 'Run as root on the Ubuntu host' >&2; exit 1; }
test -s .env || { echo 'Create .env from .env.example first' >&2; exit 1; }
chmod 600 .env
docker compose config -q
for unit in torrentduck.service torrentduck-firewall.service torrentduck-certificates.service torrentduck-certificates.timer torrentduck-backup.service torrentduck-backup.timer; do
  install -m 644 "deploy/systemd/$unit" "/etc/systemd/system/$unit"
done
install -D -m 644 deploy/systemd/docker.service.d/torrentduck-firewall.conf /etc/systemd/system/docker.service.d/torrentduck-firewall.conf
systemctl daemon-reload
sh deploy/firewall.sh
systemctl enable --now torrentduck-firewall.service
docker compose build --pull

# Recreate the attached containers before Compose replaces these networks.
set --
for network_and_range in torrentduck_rpc=172.30.20.128/25 torrentduck_torrent=172.30.40.128/25; do
  network=${network_and_range%%=*}
  expected_range=${network_and_range#*=}
  if range=$(docker network inspect --format '{{(index .IPAM.Config 0).IPRange}}' "$network" 2>/dev/null) &&
    test "$range" != "$expected_range"; then
    set -- "$@" "$network"
  fi
done
if test "$#" -gt 0; then
  docker compose stop web qbittorrent
  docker compose rm -f web qbittorrent
  docker network rm "$@"
fi

docker compose up -d --wait postgres
docker compose run --rm --no-deps --entrypoint node web --import tsx scripts/migrate-db.ts
docker compose run --rm --no-deps --user 0:0 --cap-add CHOWN --cap-add FOWNER --entrypoint install web -d -o 10000 -g 10000 -m 755 /data/studio
docker compose run --rm --no-deps --user 0:0 --cap-add CHOWN --cap-add FOWNER --entrypoint install web -d -o 10000 -g 10000 -m 700 /data/cache
docker compose up -d --wait
systemctl enable --now torrentduck.service torrentduck-certificates.timer torrentduck-backup.timer
echo 'Stack started. Finish the acceptance checks in docs/deployment.md before opening registrations.'

#!/usr/bin/env bash
# The runner and the private primary must use the same pg_repack build.
# The PGDG archive keeps the build pinned in the server image.
set -euo pipefail
PG_REPACK_VERSION="${PG_REPACK_VERSION:-1.5.3-3}"

if [ "$1" = extension ]; then
  container="${2:?primary container required}"
  docker exec -e PG_REPACK_VERSION="$PG_REPACK_VERSION" "$container" bash -c '
    set -euo pipefail
    . /etc/os-release
    echo "deb [signed-by=/usr/local/share/keyrings/postgres.gpg.asc] https://apt-archive.postgresql.org/pub/repos/apt $VERSION_CODENAME-pgdg-archive main" \
      >/etc/apt/sources.list.d/pgdg-archive.list
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends \
      "postgresql-$PG_MAJOR-repack=$PG_REPACK_VERSION.pgdg$VERSION_ID+1"' >/dev/null
  for db in template1 loom; do
    docker exec "$container" psql -U loom -d "$db" -qc "CREATE EXTENSION IF NOT EXISTS pg_repack"
  done
  exit 0
fi

[ "$1" = client ] || exit 2
: "${PG_MAJOR:?Postgres major required}"
# Extract the binary alone. Installing its package would start a second server.
keys=/usr/share/postgresql-common/pgdg
sudo install -d "$keys"
# The PGDG signing key, fingerprint B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8, pinned by hash.
sudo curl -fsSL -o "$keys/apt.postgresql.org.asc" https://www.postgresql.org/media/keys/ACCC4CF8.asc
echo "0144068502a1eddd2a0280ede10ef607d1ec592ce819940991203941564e8e76  $keys/apt.postgresql.org.asc" | sha256sum -c -
codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
echo "deb [signed-by=$keys/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt $codename-pgdg main" \
  | sudo tee /etc/apt/sources.list.d/pgdg.list >/dev/null
echo "deb [signed-by=$keys/apt.postgresql.org.asc] https://apt-archive.postgresql.org/pub/repos/apt $codename-pgdg-archive main" \
  | sudo tee /etc/apt/sources.list.d/pgdg-archive.list >/dev/null
sudo apt-get update -q
if [ "${PROFILE:-}" = storage ]; then
  sudo apt-get install -y -q --no-install-recommends "postgresql-client-$PG_MAJOR"
  echo "/usr/lib/postgresql/$PG_MAJOR/bin" >>"$GITHUB_PATH"
fi
sudo apt-get install -y -q --no-install-recommends libpq5
release=$(. /etc/os-release && echo "$VERSION_ID")
repack=$(mktemp -d)
(cd "$repack" \
  && apt-get download "postgresql-$PG_MAJOR-repack=$PG_REPACK_VERSION.pgdg$release+1" \
  && dpkg-deb -x ./*.deb .)
sudo install -m 0755 "$repack/usr/lib/postgresql/$PG_MAJOR/bin/pg_repack" /usr/local/bin/pg_repack
pg_repack --version

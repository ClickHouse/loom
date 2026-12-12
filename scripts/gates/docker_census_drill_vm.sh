#!/usr/bin/env bash
# Boot a disposable Ubuntu virtual machine and run scripts/gates/docker_census_drill.py
# in it. The drill runs a container as root in the Docker host's PID
# namespace without AppArmor; here that host is the guest, which gets this checkout's
# files and the built image on a data disk and nothing else: no Actions token, no
# runner environment, no mount of the runner's filesystem or Docker socket.
#
#   scripts/gates/docker_census_drill_vm.sh IMAGE CLICKHOUSE_IMAGE WORKDIR
#
# Needs /dev/kvm, qemu-system-x86, qemu-utils, cloud-image-utils and gpgv.
set -euo pipefail

image=$1
clickhouse_image=$2
work=$3
release=https://cloud-images.ubuntu.com/noble/current
cloud=noble-server-cloudimg-amd64.img
mkdir -p "$work/data" "$work/base"

# The cloud image, checked against Ubuntu's signed checksums.
(
  cd "$work/base"
  for name in SHA256SUMS SHA256SUMS.gpg "$cloud"; do
    curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
      --retry 3 --retry-all-errors --connect-timeout 10 --max-time 600 \
      "$release/$name" --output "$name"
  done
  gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg SHA256SUMS.gpg SHA256SUMS
  grep -E " \*?$cloud\$" SHA256SUMS | sha256sum --check --strict
)

# The data disk: the committed tree and the image under test.
git archive --format=tar HEAD > "$work/data/src.tar"
docker save "$image" > "$work/data/image.tar"
cat > "$work/data/drill.sh" << EOF
#!/bin/sh
set -eu
# docker.io is socket-activated and may not be listening when cloud-init runs this.
systemctl enable --now docker.socket docker.service
tries=0
until docker info > /dev/null 2>&1; do
  tries=\$((tries + 1))
  [ "\$tries" -le 60 ] || { echo "dockerd did not start"; exit 1; }
  sleep 2
done
mkdir /drill-src
tar -xf /drill/src.tar -C /drill-src
docker load -i /drill/image.tar
cd /drill-src
LOOM_CENSUS_DRILL_GUEST=1 python3 scripts/gates/docker_census_drill.py \
  --image '$image' --clickhouse-image '$clickhouse_image'
EOF
size=$(( $(du -sm "$work/data" | cut -f1) + 1024 ))
truncate -s "${size}M" "$work/data.img"
mkfs.ext4 -q -L drill -d "$work/data" "$work/data.img"
# The disk holds its own copy; a hosted runner has no room for two.
rm -rf "$work/data"

# The guest runs the drill once, writes its exit status to the serial console and
# powers off; the runner reads only that console.
cat > "$work/user-data" << 'EOF'
#cloud-config
package_update: true
packages: [docker.io, docker-compose-v2, python3, curl]
runcmd:
  - mkdir -p /drill && mount -o ro LABEL=drill /drill
  - sh -c 'sh /drill/drill.sh > /dev/ttyS0 2>&1; echo "CENSUS-DRILL-EXIT=$?" > /dev/ttyS0'
  - poweroff
EOF
cloud-localds "$work/seed.img" "$work/user-data"
qemu-img create -q -f qcow2 -b "$work/base/$cloud" -F qcow2 "$work/root.qcow2" 40G

timeout 50m qemu-system-x86_64 -enable-kvm -cpu host -smp "$(nproc)" -m 8G \
  -drive "file=$work/root.qcow2,if=virtio" \
  -drive "file=$work/seed.img,if=virtio,format=raw" \
  -drive "file=$work/data.img,if=virtio,format=raw,readonly=on" \
  -netdev user,id=net0 -device virtio-net-pci,netdev=net0 \
  -display none -serial "file:$work/serial.log" -no-reboot || true

# The guest wrote the log: print it with workflow commands off, under a token it
# could not have seen.
token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
echo "::stop-commands::$token"
tail -n 200 "$work/serial.log"
echo "::$token::"
grep -q '^CENSUS-DRILL-EXIT=0' "$work/serial.log"
grep -q '^PASS census drill' "$work/serial.log"

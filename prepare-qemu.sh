#!/usr/bin/env bash
# Extract a matching compiler, guest kernel, headers and QEMU without installing
# packages or changing the running kernel. Requires Ubuntu x86-64 and binutils.
set -euo pipefail
dest=${VTFS_TOOLS:-"$HOME/vtfs-check/root"}
if [[ -e "$dest" ]]; then
    echo "$dest already exists. Set VTFS_TOOLS to a new absolute path." >&2
    exit 1
fi
[[ "$dest" == /* && $(uname -m) == x86_64 ]] || exit 1
for tool in as ld objcopy python3 dpkg-deb apt-get; do command -v "$tool"; done
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
mkdir -p lists/partial sources
echo 'deb https://archive.ubuntu.com/ubuntu noble main universe' > noble.list
apt=(apt-get -o Dir::Etc::sourcelist="$work/noble.list"
     -o Dir::Etc::sourceparts="$work/sources" -o Dir::State::lists="$work/lists"
     -o Dir::State::status=/dev/null -o Dir::Cache::pkgcache=""
     -o Dir::Cache::srcpkgcache="" -o Acquire::Languages=none)
"${apt[@]}" update
"${apt[@]}" download linux-headers-6.8.0-31 linux-headers-6.8.0-31-generic \
    linux-image-6.8.0-31-generic qemu-system-x86 qemu-system-common \
    qemu-system-data seabios busybox-static cpio make gcc-13-x86-64-linux-gnu \
    cpp-13-x86-64-linux-gnu libmpc3 libisl23 libgcc-13-dev libslirp0 \
    libjpeg-turbo8 libfdt1 libpmem1 libnuma1 librdmacm1t64 libibverbs1 \
    liburing2 libfuse3-3 libaio1t64 libndctl6 libdaxctl1 libnl-route-3-200 libnl-3-200
for package in *.deb; do dpkg-deb -x "$package" root; done
mkdir -p "$(dirname "$dest")"
mv -T root "$dest"

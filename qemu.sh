#!/usr/bin/env bash
# Ubuntu x86-64: build and load the module only in a disposable guest.
set -euo pipefail
cd "$(dirname "$0")"
tools=${VTFS_TOOLS:-"$HOME/vtfs-check/root"}
usr="$tools/usr"
export KDIR="$usr/src/linux-headers-6.8.0-31-generic"
if [[ ! -x "$usr/bin/qemu-system-x86_64" || ! -d "$KDIR" ]]; then
    echo "Missing Ubuntu test tools. See RUN.md." >&2
    exit 1
fi
export PATH="$usr/bin:$PATH"
export LD_LIBRARY_PATH="$usr/lib/x86_64-linux-gnu:$tools/lib/x86_64-linux-gnu"
export QEMU_MODULE_DIR="$usr/lib/x86_64-linux-gnu/qemu"
work=$(mktemp -d)
cleanup() {
    if [[ -n ${pid:-} ]]; then
        kill "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
mkdir "$work/source"
cp Makefile server.py test_*.py "$work/"
cp source/*.[ch] "$work/source/"
cd "$work"
python3 -B -m unittest -v test_server
make -j2 CC=x86_64-linux-gnu-gcc-13 W=1
mkdir -p vm/{dev,proc,sys,mnt,tmp,bin,usr/lib}
cp "$usr/bin/busybox" vm/bin/
ln -s busybox vm/bin/sh
cp source/vtfs.ko test_mount.py vm/
cp -L /usr/bin/python3 vm/bin/python3
stdlib=$(/usr/bin/python3 -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')
cp -r "$stdlib" vm/usr/lib/
ldd /usr/bin/python3 "$stdlib"/lib-dynload/*.so |
    awk '/=> \// { print $3 } /ld-linux-x86-64.so.2 \(/ { print $1 }' |
    sort -u | xargs -r cp -L --parents -t vm/

python3 -B server.py --port 0 --db test.db >server.log &
pid=$!
for i in {1..100}; do
    [[ -s server.log ]] && break
    sleep 0.05
done
port=$(sed -n 's/^VTFS listening on 127\.0\.0\.1:\([0-9]*\),.*/\1/p' server.log)
[[ -n "$port" ]] || exit 1
echo "$port" >vm/port
if [[ ${1:-} == --shell ]]; then
    touch vm/interactive
fi
cat > vm/init <<'EOF'
#!/bin/sh
/bin/busybox --install -s /bin
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev
trap 'poweroff -f' EXIT
set -e
ip link set lo up
ip link set eth0 up
ip addr add 10.0.2.15/24 dev eth0
insmod /vtfs.ko server_ip=10.0.2.2 server_port="$(cat /port)"
for mode in ram remote; do
    echo "Testing VTFS $mode"
    opts=
    if [ "$mode" = remote ]; then opts="-o remote"; fi
    mount -t vtfs $opts demo /mnt
    python3 -B /test_mount.py /mnt
    echo hello >/mnt/a
    ln /mnt/a /mnt/b
    umount /mnt
    mount -t vtfs $opts demo /mnt
    ls -lai /mnt
    if [ "$mode" = remote ]; then
        test /mnt/a -ef /mnt/b
        test "$(cat /mnt/b)" = hello
        rm /mnt/a /mnt/b
    else
        test ! -e /mnt/a
        test ! -e /mnt/b
    fi
    umount /mnt
done
if [ -e /interactive ]; then
    echo "VTFS loaded. Try mount -t vtfs ram /mnt or mount -t vtfs -o remote demo /mnt"
    echo "Unmount and type exit to stop."
    /bin/sh || true
fi
rmmod vtfs
dmesg | grep vtfs
echo VTFS-PASS
EOF
chmod +x vm/init
(cd vm && find . | cpio -o -H newc > ../test.cpio)
runner=()
if [[ ! -f vm/interactive ]]; then
    # Keep QEMU in the terminal foreground group and avoid reading the user's TTY.
    runner=(timeout --foreground 120)
    exec </dev/null
fi
echo "Starting QEMU (Linux 6.8)..."
"${runner[@]}" qemu-system-x86_64 -L "$usr/share/qemu" \
    -bios "$usr/share/seabios/bios-256k.bin" -m 768 -cpu max -nodefaults \
    -nographic -serial stdio -no-reboot -kernel "$tools/boot/vmlinuz-6.8.0-31-generic" \
    -initrd test.cpio -append "console=ttyS0 quiet panic=1" \
    -netdev user,id=n -device virtio-net-pci,netdev=n,romfile= | tee vm.log
grep -q VTFS-PASS vm.log

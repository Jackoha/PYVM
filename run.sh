#!/usr/bin/env bash
# Build everything that is missing, then open the pyvm window: choose a kernel, a
# root filesystem and some options, or thaw a frozen machine.  Linux then runs in
# this terminal.
#
#   ./run.sh                  build what is missing, open the window
#   ./run.sh --rebuild        rebuild the kernel even if an Image already exists
#   ./run.sh --build-only     build everything, do not open the window
#
# Steps (each is skipped when its output already exists):
#   1. linux-6.1.74/      download from kernel.org, verify sha256, extract
#   2. Image              build the kernel (tools/build_linux.sh, applies linux/patches)
#   3. busybox.static     download a static riscv64 busybox (Alpine)
#   3b. apk.static        download Alpine's static apk + its signing keys
#   4. rootfs.cpio        initramfs, with apk baked in  (disk.img is only
#                         created if missing, never overwritten)
#   5. alpine.img         Alpine with apk and curl, ~30 MiB downloaded
#   6. the window         python3 -m pyvm
#
# In the VM: `poweroff -f` shuts down, Ctrl-A then X quits immediately.

set -euo pipefail
cd "$(dirname "$0")"

LINUX_VER=6.1.74
LINUX_DIR=linux-$LINUX_VER
LINUX_TAR=$LINUX_DIR.tar.xz
LINUX_URL=https://cdn.kernel.org/pub/linux/kernel/v6.x/$LINUX_TAR
LINUX_SHA256=b7fbd1d79faed2ce3570ef79dc1223e4e19c868b86326b14a435db56ebbb2022

PYTHON=${PYTHON:-python3}
REBUILD=0
RUN=1

usage() { sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

for arg in "$@"; do
    case "$arg" in
        --rebuild)    REBUILD=1 ;;
        --build-only) RUN=0 ;;
        --gui)        ;;                # what this script does anyway
        -h|--help)    usage 0 ;;
        *)            echo "unknown option: $arg" >&2; usage 1 >&2 ;;
    esac
done

# `make get-kernel` names the image after its version (Image-6.6.162), so a plain
# ./Image may well not exist.  Use the newest one that is here rather than
# building another kernel from source for no reason.
IMAGE=Image
if [ ! -f Image ]; then
    found=$(ls -t Image-* 2>/dev/null | head -1 || true)
    [ -n "$found" ] && IMAGE=$found
fi

step() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "'$1' is required ($2)"; }

# Fetch bytes s..e of url into file, resuming after dropped connections.
fetch_range() {
    local url=$1 file=$2 s=$3 e=$4 have try
    : > "$file"
    for ((try = 0; try < 30; try++)); do
        have=$(stat -c %s "$file")
        [ $((s + have)) -gt "$e" ] && return 0
        curl -sfL --connect-timeout 20 -r "$((s + have))-$e" "$url" >> "$file" || sleep 2
    done
    have=$(stat -c %s "$file")
    [ $((s + have)) -gt "$e" ]
}

# Download with many parallel connections (much faster on throttled links),
# falling back to a plain resumable curl if the size is unknown.
download() {
    local url=$1 out=$2 n=16 size chunk i s e ok=1 pids=()
    size=$(curl -sIL "$url" | tr -d '\r' | awk 'tolower($1)=="content-length:" {v=$2} END {print v}')
    if [ -n "$size" ] && [ "$size" -gt 10000000 ] 2>/dev/null; then
        chunk=$(( (size + n - 1) / n ))
        for ((i = 0; i < n; i++)); do
            s=$((i * chunk)); e=$((s + chunk - 1)); [ $e -ge "$size" ] && e=$((size - 1))
            fetch_range "$url" "$out.part$i" "$s" "$e" & pids+=($!)
        done
        for p in "${pids[@]}"; do wait "$p" || ok=0; done
        if [ $ok = 1 ]; then
            for ((i = 0; i < n; i++)); do cat "$out.part$i"; done > "$out.tmp"
            rm -f "$out".part*
            if [ "$(stat -c %s "$out.tmp")" = "$size" ]; then mv "$out.tmp" "$out"; return 0; fi
        fi
        rm -f "$out".part* "$out.tmp"
        echo "parallel download failed, retrying with a single connection"
    fi
    curl -fL --retry 10 -C - -o "$out" "$url"
}

need "$PYTHON" "Python 3.8 or newer"
command -v cc >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1 || command -v clang >/dev/null 2>&1 \
    || die "a C compiler is required (e.g. sudo apt install gcc): the VM's engine is C"

# ---------------------------------------------------------------- 1. Linux source
if [ ! -f "$LINUX_DIR/Makefile" ]; then
    need curl "to download Linux"; need sha256sum "to verify the download"
    if [ ! -f "$LINUX_TAR" ] || ! echo "$LINUX_SHA256  $LINUX_TAR" | sha256sum -c --status; then
        step "Downloading Linux $LINUX_VER (~130 MB)"
        rm -f "$LINUX_TAR"
        download "$LINUX_URL" "$LINUX_TAR"
    fi
    step "Verifying $LINUX_TAR"
    echo "$LINUX_SHA256  $LINUX_TAR" | sha256sum -c - || die "checksum mismatch; delete $LINUX_TAR and retry"
    step "Extracting $LINUX_TAR"
    tar xf "$LINUX_TAR"
else
    step "Linux source: $LINUX_DIR (present)"
fi

# ---------------------------------------------------------------- 2. kernel
if [ ! -f "$IMAGE" ] || [ $REBUILD = 1 ] || \
   { [ "$IMAGE" = Image ] && [ linux/pyvm.config -nt "$IMAGE" ]; }; then
    need make "to build the kernel"
    for t in flex bison bc perl; do need $t "to build the kernel"; done
    command -v riscv64-linux-gnu-gcc >/dev/null 2>&1 || command -v clang >/dev/null 2>&1 \
        || ls /usr/bin/clang-* >/dev/null 2>&1 \
        || die "need a riscv64 cross compiler (riscv64-linux-gnu-gcc) or clang/LLVM"
    # An earlier `sudo ./run.sh` leaves root-owned files that a normal build
    # cannot replace; say so instead of failing halfway through make.
    for f in "$LINUX_DIR" "$LINUX_DIR/build-pyvm-tiny" "$IMAGE"; do
        if [ -e "$f" ] && [ ! -w "$f" ]; then
            die "cannot write to $f (owned by $(stat -c %U "$f"), probably from an earlier sudo run).
Take the files back, then run this again without sudo:
    sudo chown -R \"\$(id -un):\$(id -gn)\" '$PWD'"
        fi
    done
    step "Building the kernel (tiny config) -> $IMAGE   (first build takes a few minutes)"
    tools/build_linux.sh "$LINUX_DIR" tiny "$PWD/$IMAGE"
else
    step "Kernel: $IMAGE (present; use --rebuild to rebuild)"
fi

# ---------------------------------------------------------------- 3. busybox
if [ ! -f busybox.static ]; then
    step "Downloading static riscv64 busybox"
    "$PYTHON" tools/get_busybox.py -o busybox.static
else
    step "Busybox: busybox.static (present)"
fi

# ------------------------------------------------------------------- 3b. apk
# Alpine's package manager, statically linked, plus the keys it verifies
# downloads with.  mkrootfs bakes both into every root filesystem it builds,
# which is what makes `apk add` work in the guest whichever root you boot.
if [ ! -f apk.static ] || [ ! -d apk-keys ]; then
    step "Fetching apk.static and Alpine's signing keys"
    if ! "$PYTHON" tools/get_apk.py -o apk.static --keys apk-keys; then
        rm -f apk.static
        printf '\033[1;33mwarning:\033[0m could not fetch apk; the guest will boot without it\n' >&2
    fi
else
    step "apk: apk.static (present)"
fi

# ---------------------------------------------------------------- 4. root filesystems
if [ ! -f rootfs.cpio ] || [ busybox.static -nt rootfs.cpio ] \
        || [ tools/mkrootfs.py -nt rootfs.cpio ] \
        || { [ -f apk.static ] && [ apk.static -nt rootfs.cpio ]; }; then
    step "Building initramfs rootfs.cpio"
    "$PYTHON" tools/mkrootfs.py --busybox busybox.static --cpio rootfs.cpio
else
    step "Initramfs: rootfs.cpio (up to date)"
fi
if [ ! -f disk.img ]; then
    if command -v mke2fs >/dev/null 2>&1 || [ -x /sbin/mke2fs ]; then
        step "Building ext4 disk image disk.img (64 MiB)"
        "$PYTHON" tools/mkrootfs.py --busybox busybox.static --ext4 disk.img --size 64
    fi
else
    step "Disk: disk.img (present, kept as is)"
fi

# ---------------------------------------------------------------- 5. Alpine
# The most useful root (it keeps your files and installs software), but not worth
# failing over: without it the window still offers the busybox ones.
if [ -f alpine.img ]; then
    step "Alpine disk: alpine.img (present, kept as is)"
elif command -v mke2fs >/dev/null 2>&1 || [ -x /sbin/mke2fs ]; then
    step "Building alpine.img (Alpine Linux with apk and curl, ~30 MiB downloaded)"
    if ! "$PYTHON" tools/mkalpine.py --ext4 alpine.img --size 512; then
        rm -f alpine.img
        printf '\033[1;33mwarning:\033[0m could not build alpine.img (no network?); run this again to retry\n' >&2
    fi
else
    printf '\033[1;33mwarning:\033[0m mke2fs (e2fsprogs) is needed to create disk images\n' >&2
fi

# ---------------------------------------------------------------- 6. the window
if [ $RUN = 0 ]; then
    step "Everything is built.  Start with: ./run.sh"
    exit 0
fi
step "Opening the pyvm window"
echo "    (Linux then runs in this terminal; 'poweroff -f' or Ctrl-A X to exit)"
exec "$PYTHON" -m pyvm

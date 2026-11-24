#!/usr/bin/env bash
# Build everything that is missing, then boot Linux on pyvm (RISC-V RV64GC).
#
#   ./run.sh                  build what is missing, boot Alpine (alpine.img):
#                             your files are kept, and apk installs software
#   ./run.sh --initrd         boot the busybox initramfs instead; disk.img is
#                             attached as /persist, so apk and your own files
#                             have somewhere that outlasts the poweroff
#   ./run.sh --disk           boot busybox on disk.img (ext4): files kept, has apk
#   ./run.sh --alpine         the default, named explicitly
#   ./run.sh --defconfig      use a stock-defconfig kernel (Image-defconfig) instead
#   ./run.sh --rebuild        rebuild the kernel even if an Image already exists
#   ./run.sh --build-only     build everything, do not boot
#   ./run.sh --mem 256        RAM size in MiB (default 128, or 256 for Alpine)
#   ./run.sh --net SPEC       network backend (default: user; see --net none, tap)
#   ./run.sh --hostfwd SPEC   forward a host port into the guest (repeatable),
#                             e.g. --hostfwd tcp::8080-:80   (see README)
#   ./run.sh -- ARGS...       extra arguments passed to `python3 -m pyvm`
#
# Steps (each is skipped when its output already exists):
#   1. linux-6.1.74/      download from kernel.org, verify sha256, extract
#   2. Image              build the kernel (tools/build_linux.sh, applies linux/patches)
#   3. busybox.static     download a static riscv64 busybox (Alpine)
#   3b. apk.static        download Alpine's static apk + its signing keys
#   4. rootfs.cpio        initramfs, with apk baked in  (disk.img is only
#                         created if missing, never overwritten)
#   4b. alpine.img        Alpine with apk and curl, ~30 MiB downloaded (default root)
#   5. boot               python3 -m pyvm ...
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
CONFIG=tiny
# Default to Alpine on a disk: an initramfs forgets everything at poweroff and
# busybox has no package manager, which makes for a VM you cannot do much with.
# Falls back to the initramfs if alpine.img cannot be built (see step 4b).
BOOT=alpine
BOOT_GIVEN=0
REBUILD=0
RUN=1
MEM=128
NET=user
FWD=
EXTRA=()

usage() { sed -n '2,27p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --initrd|--busybox) BOOT=initrd; BOOT_GIVEN=1 ;;
        --disk)       BOOT=disk;   BOOT_GIVEN=1 ;;
        --alpine)     BOOT=alpine; BOOT_GIVEN=1 ;;
        --defconfig)  CONFIG=defconfig ;;
        --rebuild)    REBUILD=1 ;;
        --build-only) RUN=0 ;;
        --mem)        MEM=${2:?--mem needs a value}; shift ;;
        --net)        NET=${2:?--net needs a value}; shift ;;
        --hostfwd)    FWD+=",hostfwd=${2:?--hostfwd needs a value}"; shift ;;
        -h|--help)    usage 0 ;;
        --)           shift; EXTRA=("$@"); break ;;
        *)            echo "unknown option: $1" >&2; usage 1 ;;
    esac
    shift
done

IMAGE=Image
[ "$CONFIG" = defconfig ] && IMAGE=Image-defconfig

# `make get-kernel`, and `g` in the boot menu, name the image after its version
# (Image-6.6.162), so a plain ./Image may well not exist.  Boot the newest one
# that is here rather than building another kernel from source for no reason.
if [ "$CONFIG" = tiny ] && [ ! -f Image ]; then
    found=$(ls -t Image-* 2>/dev/null | head -1 || true)
    if [ -n "$found" ]; then
        IMAGE=$found
    fi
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
   { [ "$CONFIG" = tiny ] && [ linux/pyvm.config -nt "$IMAGE" ]; }; then
    need make "to build the kernel"
    for t in flex bison bc perl; do need $t "to build the kernel"; done
    command -v riscv64-linux-gnu-gcc >/dev/null 2>&1 || command -v clang >/dev/null 2>&1 \
        || ls /usr/bin/clang-* >/dev/null 2>&1 \
        || die "need a riscv64 cross compiler (riscv64-linux-gnu-gcc) or clang/LLVM"
    step "Building the kernel ($CONFIG config) -> $IMAGE   (first build takes a few minutes)"
    tools/build_linux.sh "$LINUX_DIR" "$CONFIG" "$PWD/$IMAGE"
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
    elif [ "$BOOT" = disk ]; then
        die "mke2fs (e2fsprogs) is needed to create disk.img"
    fi
else
    step "Disk: disk.img (present, kept as is)"
fi

# ---------------------------------------------------------------- 4b. Alpine
# This is the default root, so a failure here must not be fatal unless the user
# asked for Alpine by name: fall back to the initramfs and say what was lost.
fallback() {
    if [ "$BOOT_GIVEN" = 1 ]; then
        die "$1"
    fi
    printf '\033[1;33mwarning:\033[0m %s\n' "$1" >&2
    echo "         Booting the busybox initramfs instead: your files will NOT be" >&2
    echo "         kept and there is no apk.  ./run.sh --alpine retries Alpine." >&2
    BOOT=initrd
}
if [ "$BOOT" = alpine ] && [ ! -f alpine.img ]; then
    if command -v mke2fs >/dev/null 2>&1 || [ -x /sbin/mke2fs ]; then
        step "Building alpine.img (Alpine Linux with apk and curl, ~30 MiB downloaded)"
        if ! "$PYTHON" tools/mkalpine.py --ext4 alpine.img --size 512; then
            rm -f alpine.img
            fallback "could not build alpine.img (no network, or the Alpine mirror is down)"
        fi
    else
        fallback "mke2fs (e2fsprogs) is needed to create alpine.img"
    fi
elif [ "$BOOT" = alpine ]; then
    step "Alpine disk: alpine.img (present, kept as is)"
fi

# ---------------------------------------------------------------- 5. boot
if [ $RUN = 0 ]; then
    step "Everything is built.  Boot with: ./run.sh"
    exit 0
fi
case "$BOOT" in
    disk)   ARGS=(-k "$IMAGE" -d disk.img) ;;
    alpine) ARGS=(-k "$IMAGE" -d alpine.img); [ "$MEM" -lt 256 ] && MEM=256 ;;
    # The initramfs root is RAM, so attach the disk alongside it: /init mounts
    # it at /persist, which is where apk installs and where files survive.
    *)      ARGS=(-k "$IMAGE" -i rootfs.cpio -d disk.img) ;;
esac
case "$BOOT" in
    alpine) echo "    (Alpine: your files are kept, and 'apk add <package>' works)" ;;
    disk)   echo "    (disk.img: your files are kept, and 'apk add <package>' works)" ;;
    *)      echo "    (initramfs: / is RAM, but /persist is disk.img -- apk installs there)" ;;
esac
[ "$CONFIG" = defconfig ] && [ "$MEM" -lt 256 ] && MEM=256
if [ -n "$FWD" ]; then
    case "$NET" in
        user*) NET=$NET$FWD ;;
        *)     die "--hostfwd only applies to user networking (--net is '$NET')" ;;
    esac
fi
ARGS+=(--net "$NET")
step "Booting: $PYTHON -m pyvm ${ARGS[*]} -m $MEM ${EXTRA[*]:-}"
echo "    (shell prompt after ~15 s; 'poweroff -f' or Ctrl-A X to exit)"
exec "$PYTHON" -m pyvm "${ARGS[@]}" -m "$MEM" "${EXTRA[@]}"

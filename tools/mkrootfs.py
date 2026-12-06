#!/usr/bin/env python3
"""Build a root filesystem for pyvm without root privileges.

Outputs an initramfs (newc cpio, written in pure Python) and/or an ext4 disk
image (via `mke2fs -d`, from e2fsprogs).

Examples:
    # busybox initramfs  ->  python -m pyvm -k Image -i rootfs.cpio
    python tools/mkrootfs.py --busybox busybox.static --cpio rootfs.cpio

    # busybox ext4 disk  ->  python -m pyvm -k Image -d disk.img
    python tools/mkrootfs.py --busybox busybox.static --ext4 disk.img --size 64

    # add your own files (e.g. cross-compiled programs) on top
    python tools/mkrootfs.py --busybox busybox.static --dir myfiles --cpio rootfs.cpio

Device nodes (/dev/console, /dev/null) are written straight into the cpio
archive, so no mknod is needed; on the ext4 disk the kernel's devtmpfs
provides them.
"""

import argparse
import glob
import gzip
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile

INIT_SCRIPT = r'''#!/bin/busybox sh
/bin/busybox mkdir -p /proc /sys /dev /tmp /run /root /mnt /sbin /usr/bin /usr/sbin
# mkrootfs bakes busybox's applet links into the image, so this line is only
# a fallback: it runs when they are missing (a hand-built root, or a busybox
# whose applet table mkrootfs could not read).  Doing it here instead costs
# 6.3 M emulated instructions on an initramfs, and 30.6 M on a disk root.
[ -e /bin/ls ] || /bin/busybox --install -s
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev 2>/dev/null
mount -t tmpfs tmpfs /tmp
hostname pyvm
export HOME=/root PATH=/sbin:/usr/sbin:/bin:/usr/bin PS1='\u@\h:\w\$ '
cd /root
# Networking: pyvm's virtio-net appears as eth0.  Ask its built-in DHCP server
# for an address; with "--net none" there is no eth0 and this is skipped.
ifconfig lo 127.0.0.1 netmask 255.0.0.0 up 2>/dev/null
if [ -d /sys/class/net/eth0 ]; then
    ip link set eth0 up 2>/dev/null
    if udhcpc -i eth0 -q -n -t 5 -T 1 -s /usr/share/udhcpc/default.script \
            >/dev/null 2>&1; then
        net="eth0 $(ifconfig eth0 | sed -n 's/.*inet addr:\([0-9.]*\).*/\1/p')"
    else
        net="eth0 (no DHCP lease)"
    fi
else
    net="none"
fi
# Say plainly whether files written here will still be here next boot: an
# initramfs root lives in RAM, a /dev/vda root is the disk image on the host.
rootdev=$(awk '$2 == "/" { print $1; exit }' /proc/mounts)
case "$rootdev" in
    /dev/*) store="$rootdev - changes are saved" ;;
    *)
        # The root is RAM, so nothing written to it outlasts the VM.  When a
        # disk was attached as well (-i rootfs.cpio -d disk.img), mount it:
        # that gives this boot somewhere that does last, and it is where apk
        # installs to (see /usr/bin/apk).
        store="initramfs (RAM) - changes are LOST at poweroff"
        if [ -b /dev/vda ] && mount -t ext4 /dev/vda /persist 2>/dev/null; then
            mkdir -p /persist/lib /persist/usr/lib /persist/var/cache/apk
            # A musl program names its loader by absolute path, so /lib has to
            # lead into the disk or an installed program cannot start at all;
            # its shared libraries are then found through LD_LIBRARY_PATH.
            ln -sf /persist/lib/ld-musl-riscv64.so.1 /lib/ld-musl-riscv64.so.1
            PATH="$PATH:/persist/usr/sbin:/persist/usr/bin:/persist/sbin:/persist/bin"
            export LD_LIBRARY_PATH=/persist/lib:/persist/usr/lib
            store="$store, but /persist is /dev/vda and IS saved (apk installs there)"
        else
            store="$store; attach a disk (-d disk.img) for /persist and apk"
        fi
        ;;
esac
echo
echo "Welcome to Linux on pyvm (RISC-V RV64GC emulated in Python)"
uname -a
echo "Network: $net"
echo "Storage: $store"
echo "Type 'exit' or 'poweroff' to shut down."
# Run the shell on the real console device so it gets a controlling tty (job
# control, Ctrl-C).  It runs as a child: this script is PID 1, and PID 1 must
# never exit (the kernel panics), so when the shell exits we power off cleanly.
con=$(cat /sys/class/tty/console/active 2>/dev/null)
con=${con##* }
[ -c "/dev/$con" ] || con=console
# busybox poweroff/halt/reboot (without -f) ask PID 1 via a signal
trap 'sync; poweroff -f' USR1 USR2
trap 'sync; reboot -f' TERM
setsid sh -c "exec sh -l </dev/$con >/dev/$con 2>&1" &
wait $!                  # (a foreground command would delay the traps)
echo "Shell exited, powering off."
sync
poweroff -f
'''

UDHCPC_SCRIPT = r'''#!/bin/sh
# Called by busybox udhcpc to apply (or drop) a lease.  $1 is the event.
[ -n "$1" ] || { echo "udhcpc: called with no action" >&2; exit 1; }
case "$1" in
    deconfig)
        ifconfig "$interface" 0.0.0.0
        ;;
    renew | bound)
        ifconfig "$interface" "$ip" netmask "${subnet:-255.255.255.0}"
        if [ -n "$router" ]; then
            while route del default gw 0.0.0.0 dev "$interface" 2>/dev/null; do :; done
            for r in $router; do
                route add default gw "$r" dev "$interface"
            done
        fi
        : > /etc/resolv.conf
        [ -n "$domain" ] && echo "search $domain" >> /etc/resolv.conf
        for s in $dns; do
            echo "nameserver $s" >> /etc/resolv.conf
        done
        ;;
    leasefail | nak)
        echo "udhcpc: $1" >&2
        ;;
esac
exit 0
'''

APK_WRAPPER = r'''#!/bin/sh
# apk on pyvm: Alpine's package manager, aimed at a filesystem that lasts.
#
# Where it installs depends on how this VM was booted:
#
#   root on a disk (--disk, --alpine)  straight into /, the way apk normally
#                                      works -- the root already persists
#   root in RAM (the initramfs)        into /persist, the disk image /init
#                                      mounted; installing into a RAM root
#                                      would not outlast the poweroff
#
# For the second case /init also puts /persist's directories on PATH and
# points the musl loader into it, so a program installed here runs by name
# just as it would on a disk root.
#
# The repositories are plain http on purpose.  apk checks every index and
# every package against the RSA public keys in /etc/apk/keys, so what makes a
# download trustworthy is its signature, not the transport -- and TLS inside
# an emulator running at a couple of MIPS costs far more than it adds here.
set -e
case "$(awk '$2 == "/" { print $1; exit }' /proc/mounts)" in
    /dev/*) root=/ ;;
    *)
        if grep -q ' /persist ' /proc/mounts; then
            root=/persist
        else
            echo "apk: the root filesystem is RAM and there is no disk mounted" >&2
            echo "     at /persist, so anything installed now would be gone at" >&2
            echo "     the next poweroff.  Boot with a disk attached:" >&2
            echo "       ./run.sh --initrd    (attaches disk.img for you)" >&2
            echo "       python3 -m pyvm -k Image -i rootfs.cpio -d disk.img" >&2
            exit 1
        fi
        ;;
esac
# A fresh disk has no package database; create it on first use.
[ -e "$root/lib/apk/db/installed" ] || set -- --initdb "$@"
# The keys and the repository list are read from this root filesystem (absolute
# paths are not relative to --root), so one copy serves both cases above.
exec /sbin/apk.static --root "$root" \
    --repositories-file /etc/apk/repositories \
    --keys-dir /etc/apk/keys \
    --cache-dir "$root/var/cache/apk" "$@"
'''

# Alpine's index and packages are signed, and apk verifies them against
# /etc/apk/keys; see the note in APK_WRAPPER about why these are not https.
APK_REPOSITORIES = b"""http://dl-cdn.alpinelinux.org/alpine/v3.20/main
http://dl-cdn.alpinelinux.org/alpine/v3.20/community
"""

RESOLV_CONF = b"""# pyvm's user-mode networking answers DNS on 10.0.2.3.
# udhcpc rewrites this file from the DHCP lease.
nameserver 10.0.2.3
"""

HOSTS = b"""127.0.0.1\tlocalhost
::1\t\tlocalhost
10.0.2.15\tpyvm
10.0.2.2\thost gateway
"""

DIRS = ('bin', 'sbin', 'dev', 'etc', 'proc', 'sys', 'tmp', 'root', 'mnt', 'run',
        'lib', 'persist', 'var', 'var/cache',
        'etc/apk', 'etc/apk/keys',
        'usr', 'usr/bin', 'usr/sbin', 'usr/share', 'usr/share/udhcpc')

# ------------------------------------------------------------------ applets
# `busybox --install -s` makes one symlink per applet at boot: 303 symlink()
# calls plus a fork and exec of busybox.  busybox carries the same table it
# walks inside the binary, so the links can be made out here instead, once,
# while the image is built.  Measured with tests/boot_phases.py (RV64GC,
# 128 MiB, instructions to the shell prompt):
#
#   ext4 disk root, first boot   73.4 M -> 43.0 M   -41%
#   initramfs, every boot        48.6 M -> 46.5 M   -4.3%
#
# The disk saves so much more because each symlink is a journalled ext4
# metadata write through the emulated virtio-blk device: 30.6 M instructions
# for the 303 links, against 6.3 M for the same links in a ramfs.  The
# initramfs then gives most of that back -- the kernel has to unpack 303 more
# cpio entries, 4.2 M -- so its net win is small but applies to every boot,
# while the disk only pays on the first one (after that the links are on it).
#
# Hardlinks were tried instead and are worse than doing nothing: 50.9 M,
# because the kernel links *and* opens each entry while unpacking.
APPLET_DIRS = ('', 'bin', 'sbin', 'usr/bin', 'usr/sbin')

# Applets whose install directory busybox has not moved in many years.  They
# pick out which of the nibble arrays in .rodata is applet_install_loc, and
# double as a check that the parse means what we think it does.
APPLET_PROBES = {'sh': 1, 'ls': 1, 'cat': 1, 'mount': 1, 'mkdir': 1, 'echo': 1,
                 'init': 2, 'ifconfig': 2, 'route': 2, 'halt': 2, 'reboot': 2}

# Without these the init script cannot reach a shell prompt, so a parse that
# does not contain every one of them is treated as a failed parse.
APPLET_NEEDED = ('sh', 'ash', 'ls', 'cat', 'echo', 'mkdir', 'mount', 'hostname',
                 'uname', 'sed', 'awk', 'ifconfig', 'route', 'ip', 'udhcpc',
                 'setsid', 'sync', 'poweroff', 'reboot', 'test')

APPLET_NAME = re.compile(r'[\w.\[-]{1,24}\Z')


def _nibble(blob, base, i):
    """applet_install_loc is two applets per byte, low nibble first."""
    byte = blob[base + i // 2]
    return (byte >> 4) if (i & 1) else (byte & 0xf)


def busybox_applets(blob):
    """Read busybox's applet table out of the binary: [(dir, name), ...].

    busybox keeps the applet names in .rodata as one NUL-separated blob, and
    the directory each applet installs into in a parallel array of nibbles
    (libbb/appletlib.c: APPLET_INSTALL_LOC, install_dir[]).  Neither is a
    symbol we can look up in a stripped static binary, so they are found by
    shape: the names start with the two applets that sort first, "[" and
    "[[", and the array is the one run of nibbles, none larger than 4, that
    puts every probe applet in the directory it is known to install into.

    Returns [] -- never a guess -- if anything is not as expected; the caller
    then leaves the job to `busybox --install -s` in the guest.
    """
    start = blob.find(b'[\x00[[\x00')
    end = blob.find(b'\x00\x00', start) if start >= 0 else -1
    if end < 0:
        return []
    names = [n.decode('ascii', 'replace') for n in blob[start:end].split(b'\x00')]
    if not 50 <= len(names) <= 2000 or not all(APPLET_NAME.match(n) for n in names):
        return []
    index = {n: i for i, n in enumerate(names)}
    probes = [(index[n], d) for n, d in APPLET_PROBES.items() if n in index]
    if len(probes) < 6:
        return []

    # Candidate positions: runs of bytes whose both nibbles are a valid
    # directory index, long enough to hold the whole array.
    need = (len(names) + 1) // 2
    cls = ''.join('\\x%02x' % c for c in range(256)
                  if (c & 0xf) < len(APPLET_DIRS) and (c >> 4) < len(APPLET_DIRS))
    found = None
    for run in re.finditer(('[%s]{%d,}' % (cls, need)).encode(), blob):
        for base in range(run.start(), run.end() - need + 1):
            if all(_nibble(blob, base, i) == d for i, d in probes):
                if found is not None:
                    return []                 # ambiguous: do not pick one
                found = base
    if found is None:
        return []
    return [(APPLET_DIRS[_nibble(blob, found, i)], n) for i, n in enumerate(names)]


def add_applets(w, blob, made):
    """Pre-make the applet symlinks, skipping paths populate() already wrote.

    Returns the number of links created, 0 when the table could not be read.
    """
    applets = busybox_applets(blob)
    missing = [n for n in APPLET_NEEDED if n not in {name for _, name in applets}]
    if not applets or missing:
        why = ('is missing %s' % ', '.join(missing)) if applets else 'could not be read'
        sys.stderr.write("mkrootfs: busybox's applet table %s; the guest will run "
                         "`busybox --install -s` at boot instead\n" % why)
        return 0
    for d in sorted({d for d, _ in applets} - set(DIRS) - {''}):
        w.dir(d)
    n = 0
    for d, name in applets:
        path = os.path.normpath(os.path.join(d, name))
        if path in made:
            continue
        w.symlink(path, '/bin/busybox')
        n += 1
    return n


# ---------------------------------------------------------------------- cpio
class CpioWriter:
    def __init__(self):
        self.out = bytearray()
        self.ino = 721

    def _entry(self, name, mode, data=b'', nlink=1, rdev=(0, 0)):
        nb = (name.lstrip('/') or '.').encode() + b'\0'
        self.ino += 1
        fields = [self.ino, mode, 0, 0, nlink, 0, len(data), 0, 0, rdev[0], rdev[1], len(nb), 0]
        self.out += b'070701' + b''.join(b'%08X' % f for f in fields) + nb
        self.out += b'\0' * (-len(self.out) % 4)
        self.out += data
        self.out += b'\0' * (-len(self.out) % 4)

    def dir(self, name, perm=0o755):
        self._entry(name, stat.S_IFDIR | perm, nlink=2)

    def file(self, name, data, perm=0o644):
        self._entry(name, stat.S_IFREG | perm, data)

    def symlink(self, name, target):
        self._entry(name, stat.S_IFLNK | 0o777, target.encode())

    def chardev(self, name, major, minor, perm=0o600):
        self._entry(name, stat.S_IFCHR | perm, rdev=(major, minor))

    def finish(self):
        self._entry('TRAILER!!!', 0)
        self.out += b'\0' * (-len(self.out) % 512)
        return bytes(self.out)


# ---------------------------------------------------------------------- directory
class DirWriter:
    """Same interface as CpioWriter, but materialises the tree on disk."""

    def __init__(self, root):
        self.root = root

    def _p(self, name, follow=False):
        # The interface uses guest-absolute names, but parent components in the
        # host staging tree must never redirect a write through a symlink.
        rel = posixpath.normpath(name.lstrip('/'))
        if rel in ('', '.', '..') or rel.startswith('../'):
            raise ValueError('unsafe root filesystem path %r' % name)
        root = os.path.realpath(self.root)
        path = os.path.join(root, *rel.split('/'))
        check = os.path.realpath(path if follow else os.path.dirname(path))
        if os.path.commonpath((root, check)) != root:
            raise ValueError('root filesystem path escapes through a symlink: %r' % name)
        return path

    def dir(self, name, perm=0o755):
        path = self._p(name)
        if os.path.islink(path):
            os.remove(path)
        os.makedirs(path, exist_ok=True)
        os.chmod(path, perm)

    def file(self, name, data, perm=0o644):
        path = self._p(name)
        if os.path.lexists(path):
            os.remove(path)
        with open(path, 'wb') as f:
            f.write(data)
        os.chmod(path, perm)

    def symlink(self, name, target):
        if os.path.lexists(self._p(name)):
            os.remove(self._p(name))
        os.symlink(target, self._p(name))

    def chardev(self, name, major, minor, perm=0o600):
        pass            # needs root; devtmpfs provides /dev on a disk root


def add_tree(w, root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        rel = os.path.relpath(dirpath, root)
        if rel != '.':
            w.dir(rel, stat.S_IMODE(os.lstat(dirpath).st_mode))
        links = [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]
        for fn in sorted(filenames + links):
            full = os.path.join(dirpath, fn)
            name = os.path.normpath(os.path.join(rel, fn))
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                w.symlink(name, os.readlink(full))
            elif stat.S_ISREG(st.st_mode):
                with open(full, 'rb') as f:
                    w.file(name, f.read(), stat.S_IMODE(st.st_mode))


def add_apk(w, a):
    """Bake Alpine's static apk into the image, so the guest can install things.

    Three parts have to be present for `apk add` to work in the guest: the
    statically linked binary (it must run in a root filesystem that has no
    libraries yet), the RSA public keys every index and package is checked
    against, and the list of repositories.  tools/get_apk.py fetches the first
    two; returns the number of keys installed, or 0 if apk was left out."""
    if not os.path.exists(a.apk):
        sys.stderr.write('mkrootfs: %s not found; the guest will have no apk '
                         '(run tools/get_apk.py to fetch it)\n' % a.apk)
        return 0
    keys = sorted(glob.glob(os.path.join(a.apk_keys, '*.pub'))) \
        if os.path.isdir(a.apk_keys) else []
    if not keys:
        sys.stderr.write('mkrootfs: no signing keys in %s/; leaving apk out, since '
                         'without them it would refuse every package it fetches\n'
                         % a.apk_keys)
        return 0
    with open(a.apk, 'rb') as f:
        w.file('sbin/apk.static', f.read(), 0o755)
    for k in keys:
        with open(k, 'rb') as f:
            w.file('etc/apk/keys/' + os.path.basename(k), f.read())
    w.file('etc/apk/repositories', APK_REPOSITORIES)
    w.file('etc/apk/arch', b'riscv64\n')
    w.file('usr/bin/apk', APK_WRAPPER.encode(), 0o755)
    return len(keys)


def populate(w, a):
    for d in DIRS:
        w.dir(d, 0o1777 if d == 'tmp' else 0o755)
    w.chardev('dev/console', 5, 1)
    w.chardev('dev/null', 1, 3, 0o666)
    if a.busybox:
        with open(a.busybox, 'rb') as f:
            blob = f.read()
        w.file('bin/busybox', blob, 0o755)
        w.symlink('bin/sh', 'busybox')
        init = INIT_SCRIPT
        if a.init:
            with open(a.init) as f:
                init = f.read()
        w.file('init', init.encode(), 0o755)          # initramfs entry point
        w.symlink('sbin/init', '../init')              # disk root entry point
        w.file('etc/passwd', b'root:x:0:0:root:/root:/bin/sh\n')
        w.file('etc/group', b'root:x:0:\n')
        w.file('etc/hostname', b'pyvm\n')
        w.file('etc/hosts', HOSTS)
        w.file('etc/resolv.conf', RESOLV_CONF)
        w.file('usr/share/udhcpc/default.script', UDHCPC_SCRIPT.encode(), 0o755)
        if not a.no_apk:
            a.apk_keys_added = add_apk(w, a)
        if not a.no_applets:
            # after the files above, so none of them is overwritten by an
            # applet of the same name -- in particular /sbin/init, which is
            # the disk root's entry point and also a busybox applet.
            made = {'bin/busybox', 'bin/sh', 'init', 'sbin/init',
                    'usr/bin/apk', 'sbin/apk.static'}
            a.applets_made = add_applets(w, blob, made)
    for d in a.dir:
        add_tree(w, d)


def chown_root(image, tree):
    """mke2fs -d copies the host user's uid/gid; make every file root-owned."""
    debugfs = shutil.which('debugfs') or '/sbin/debugfs'
    cmds = []
    for dirpath, dirnames, filenames in os.walk(tree):
        for name in [''] + dirnames + filenames:
            path = '/' + os.path.relpath(os.path.join(dirpath, name), tree)
            path = os.path.normpath(path)
            cmds += ['sif "%s" uid 0' % path, 'sif "%s" gid 0' % path]
    with tempfile.NamedTemporaryFile('w', suffix='.debugfs') as f:
        f.write('\n'.join(sorted(set(cmds))) + '\n')
        f.flush()
        subprocess.run([debugfs, '-w', '-f', f.name, image], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def applet_note(a):
    note = ', %d busybox applet links' % a.applets_made if a.applets_made else ''
    if getattr(a, 'apk_keys_added', 0):
        note += ', apk (%d keys)' % a.apk_keys_added
    return note


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--busybox', help='statically linked riscv64 busybox (see tools/get_busybox.py)')
    p.add_argument('--init', help='custom init script (default: start a busybox shell)')
    p.add_argument('--dir', action='append', default=[], help='extra directory tree to add (repeatable)')
    p.add_argument('--apk', default='apk.static', metavar='FILE',
                   help='static riscv64 apk to bake in (default: ./apk.static, '
                        'see tools/get_apk.py)')
    p.add_argument('--apk-keys', default='apk-keys', metavar='DIR',
                   help="directory of Alpine's package-signing keys "
                        '(default: ./apk-keys)')
    p.add_argument('--no-apk', action='store_true',
                   help='do not install apk, even if apk.static is there')
    p.add_argument('--no-applets', action='store_true',
                   help="do not pre-make busybox's applet links; let the guest run"
                        ' `busybox --install -s` at boot instead (which costs it'
                        ' 6.3 M instructions on an initramfs, 30.6 M on a disk)')
    p.add_argument('--cpio', metavar='FILE', help='write an initramfs (newc cpio)')
    p.add_argument('--gzip', action='store_true', help='gzip the initramfs')
    p.add_argument('--ext4', metavar='FILE', help='write an ext4 disk image (needs mke2fs)')
    p.add_argument('--size', type=int, default=64, help='ext4 image size in MiB (default 64)')
    a = p.parse_args()
    a.applets_made = 0
    a.apk_keys_added = 0
    if not (a.busybox or a.dir):
        p.error('need --busybox and/or --dir')
    if not (a.cpio or a.ext4):
        p.error('need --cpio and/or --ext4')

    if a.cpio:
        w = CpioWriter()
        populate(w, a)
        data = w.finish()
        if a.gzip:
            data = gzip.compress(data, 9)
        with open(a.cpio, 'wb') as f:
            f.write(data)
        print('wrote %s (%d KiB%s)' % (a.cpio, len(data) >> 10, applet_note(a)))

    if a.ext4:
        mke2fs = shutil.which('mke2fs') or '/sbin/mke2fs'
        tmp = tempfile.mkdtemp(prefix='pyvm-rootfs-')
        try:
            populate(DirWriter(tmp), a)
            if os.path.exists(a.ext4):
                os.remove(a.ext4)
            subprocess.run([mke2fs, '-q', '-t', 'ext4', '-E', 'root_owner=0:0', '-d', tmp,
                            a.ext4, '%dM' % a.size], check=True)
            chown_root(a.ext4, tmp)
        finally:
            shutil.rmtree(tmp)
        print('wrote %s (%d MiB ext4%s)' % (a.ext4, a.size, applet_note(a)))


if __name__ == '__main__':
    sys.exit(main())

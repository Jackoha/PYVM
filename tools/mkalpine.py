#!/usr/bin/env python3
"""Build an Alpine Linux root filesystem for pyvm, with a working package manager.

The busybox image that `mkrootfs.py` builds is deliberately tiny and has no way
to install anything.  This builds a real (if small) distribution instead: Alpine
riscv64, which brings `apk`, so inside the guest you can

    apk update && apk add curl jq git python3

Packages named on the command line are unpacked at build time, so they work on
the very first boot without needing the network:

    python3 tools/mkalpine.py --ext4 alpine.img            # curl is preinstalled
    python3 tools/mkalpine.py --ext4 alpine.img --pkg jq --pkg tmux
    python3 tools/mkalpine.py --cpio alpine.cpio --size 512

Then boot it like any other pyvm disk:

    python3 -m pyvm -k Image -d alpine.img

Everything comes from Alpine's CDN over HTTPS; the .apk files are signed, and
the root filesystem tarball is checked against its published sha256.
"""

import argparse
import collections
import hashlib
import io
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mkrootfs import (CpioWriter, DirWriter, INIT_SCRIPT, UDHCPC_SCRIPT,     # noqa: E402
                      HOSTS, add_tree, chown_root)

MIRROR = 'https://dl-cdn.alpinelinux.org/alpine'
BRANCH = 'v3.20'
ARCH = 'riscv64'
DEFAULT_PKGS = ['curl', 'ca-certificates']

# Claude Code, baked into the image (see --claude-code).  2.1.112 is the last
# release that ships as a single bundled cli.js, which runs under Node on any
# CPU; from 2.1.113 the package only installs a native binary, and there is none
# for riscv64.  Node itself is packaged for riscv64 only on Alpine's rolling
# `edge`, so --claude-code builds from there.
CLAUDE_CODE_VERSION = '2.1.112'
CLAUDE_CODE_BRANCH = 'edge'
CLAUDE_CODE_PKGS = ['nodejs', 'ripgrep', 'git']   # Node runs it; rg/git it expects to find
NPM_REGISTRY = 'https://registry.npmjs.org'
NODE_MODULES = 'usr/lib/node_modules/@anthropic-ai/claude-code'

REPOSITORIES = """\
{mirror}/{branch}/main
{mirror}/{branch}/community
"""

RESOLV = b"""# pyvm's user-mode networking answers DNS on 10.0.2.3.
# udhcpc rewrites this file from the DHCP lease.
nameserver 10.0.2.3
"""

# Alpine's own inittab expects OpenRC, which a minirootfs does not have; pyvm
# supplies its own /init instead (see mkrootfs.py) and this keeps busybox init
# from fighting it if anything ever runs it.
INITTAB = b"""::sysinit:/init
::respawn:/sbin/getty -L ttyS0 115200 vt100
::ctrlaltdel:/sbin/reboot
::shutdown:/bin/umount -a -r
"""


def fetch(url, what, timeout=180):
    sys.stderr.write('  fetching %s\n' % what)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------- apk index
def load_index(repo):
    """Parse an Alpine APKINDEX into (packages, provides-map)."""
    raw = fetch(repo + '/APKINDEX.tar.gz', 'package index for %s' % repo.rsplit('/', 2)[-2])
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as t:
        text = t.extractfile('APKINDEX').read().decode('utf-8', 'replace')
    pkgs, cur = [], {}
    for line in text.split('\n'):
        if not line:
            if cur:
                pkgs.append(cur)
                cur = {}
            continue
        key, _, value = line.partition(':')
        cur.setdefault(key, []).append(value)
    if cur:
        pkgs.append(cur)
    provides = {}
    for p in pkgs:
        p['repo'] = repo
        provides.setdefault(p['P'][0], p)
        for token in (p.get('p') or [''])[0].split():
            provides.setdefault(token.split('=')[0], p)
    return pkgs, provides


def bare(dep):
    """'so:libz.so.1=1' / 'musl>=1.2' -> the name we look up."""
    return re.split(r'[=<>~]', dep, 1)[0]


def resolve(roots, provides):
    """Every package needed for `roots`, dependencies first."""
    seen, chosen, queue = set(), {}, collections.deque(roots)
    missing = []
    while queue:
        dep = queue.popleft()
        if dep.startswith('!'):
            continue                            # a conflict marker, not a dependency
        name = bare(dep)
        if name in seen:
            continue
        seen.add(name)
        p = provides.get(name)
        if p is None:
            missing.append(name)
            continue
        chosen.setdefault(p['P'][0], p)
        queue.extend((p.get('D') or [''])[0].split())
    return list(chosen.values()), missing


QEMU = 'qemu-riscv64-static'


def qemu_user():
    """A riscv64 user-mode emulator on the host, or None.

    With one of these we can run the guest's own apk here instead of inside the
    VM: it is tens of times faster and, unlike unpacking .apk files ourselves,
    it updates apk's installed database so the guest knows what it has."""
    for name in (QEMU, 'qemu-riscv64'):
        path = shutil.which(name)
        if path:
            return path
    return None


def apk_install(tree, names, qemu, scripts=False):
    """Run the guest's apk on the host, against `tree` as its root."""
    apk = output_path(tree, 'sbin/apk', follow=True)
    if not os.path.exists(apk):
        raise SystemExit('%s has no /sbin/apk to run' % tree)
    # The image resolves DNS through pyvm's virtual server, which does not exist
    # out here, so lend apk the host's resolver for the duration.
    resolv = output_path(tree, 'etc/resolv.conf')
    saved = None
    if os.path.exists(resolv) and not os.path.islink(resolv):
        with open(resolv, 'rb') as f:
            saved = f.read()
    try:
        with open('/etc/resolv.conf', 'rb') as f:
            write(tree, 'etc/resolv.conf', f.read())
    except OSError:
        pass
    cmd = [qemu, '-L', tree, apk, '--root', tree, '--no-progress',
           '--no-interactive', '--no-cache']
    if not scripts:
        # post-install scripts are run through chroot(), which needs privileges
        cmd.append('--no-scripts')
    sys.stderr.write('  apk add %s   (on the host, through %s)\n'
                     % (' '.join(names), os.path.basename(qemu)))
    p = subprocess.run(cmd + ['add'] + list(names), capture_output=True)
    out = (p.stdout + p.stderr).decode('utf-8', 'replace')
    for line in out.splitlines():
        if line.strip():
            sys.stderr.write('    %s\n' % line.rstrip())
    try:
        if saved is not None:
            write(tree, 'etc/resolv.conf', saved)
    except OSError:
        pass
    if p.returncode != 0:
        raise SystemExit('apk failed (exit %d)' % p.returncode)
    return out


def add_packages(tree, names, mirror, branch, arch, prefer_apk=True):
    """Install packages into an extracted tree, the best way available."""
    qemu = qemu_user() if prefer_apk else None
    if qemu:
        apk_install(tree, names, qemu)
        return None                     # apk reported what it did
    sys.stderr.write('  no riscv64 user-mode emulator found; unpacking .apk files\n'
                     '  myself (apk\'s database will not record them -- install\n'
                     '  qemu-user-static for a proper install)\n')
    return install_packages(tree, names, mirror, branch, arch)


def install_packages(tree, names, mirror, branch, arch):
    """Unpack packages (and their dependencies) into an already-extracted tree."""
    provides = {}
    for section in ('main', 'community'):
        repo = '%s/%s/%s/%s' % (mirror, branch, section, arch)
        _, prov = load_index(repo)
        for key, value in prov.items():
            provides.setdefault(key, value)
    pkgs, missing = resolve(names, provides)
    if missing:
        raise SystemExit('cannot resolve: %s' % ', '.join(sorted(missing)))
    pkgs.sort(key=lambda p: p['P'][0])
    total = sum(int(p['S'][0]) for p in pkgs)
    sys.stderr.write('  %d packages to unpack (%.1f MiB of downloads)\n'
                     % (len(pkgs), total / (1 << 20)))
    for p in pkgs:
        name, ver = p['P'][0], p['V'][0]
        data = fetch('%s/%s-%s.apk' % (p['repo'], name, ver), '%s %s' % (name, ver))
        extract_apk(data, tree)
    return pkgs


def bake_claude_code(tree, version):
    """Unpack the pure-JS Claude Code CLI into the image's global node_modules and
    put `claude` on the PATH, so a freshly built image has it ready offline.

    The npm package's `vendor/` tree -- ripgrep builds for other CPUs and a
    JetBrains plugin, ~65 MiB and none of it riscv64 -- is dropped; the guest's
    own `ripgrep` package does the searching instead.  `cli.js` is a single
    bundle with no dependencies, so Node is all it needs -- plus a kernel with
    madvise(), which linux/pyvm.config enables; without it V8 aborts."""
    url = '%s/@anthropic-ai/claude-code/-/claude-code-%s.tgz' % (NPM_REGISTRY, version)
    data = fetch(url, 'Claude Code %s from npm (~36 MiB)' % version, timeout=300)
    kept = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as t:
        members = []
        for m in t.getmembers():
            if not m.name.startswith('package/'):
                continue
            rel = m.name[len('package/'):]
            if not rel or rel == 'vendor' or rel.startswith('vendor/'):
                continue                        # other-CPU binaries, the IDE plugin
            m.name = NODE_MODULES + '/' + rel   # re-root under node_modules
            members.append(m)
            if m.isfile():
                kept += 1
        untar(t, tree, members)
    cli = os.path.join(tree, NODE_MODULES, 'cli.js')
    if not os.path.exists(cli):
        raise SystemExit('Claude Code %s had no cli.js -- cannot bake it' % version)
    os.chmod(cli, 0o755)
    # A wrapper, not a bare symlink: Claude Code looks for its vendored ripgrep,
    # which has no riscv64 build, unless told to use the one on the PATH.
    root = '/' + NODE_MODULES
    write(tree, NODE_MODULES + '/pyvm-compat.cjs', CLAUDE_COMPAT)
    write(tree, 'usr/bin/claude', (CLAUDE_LAUNCHER % (root, root)).encode(), 0o755)
    write(tree, 'etc/profile.d/claude-code.sh', CLAUDE_MOTD, 0o644)
    sys.stderr.write('  baked Claude Code %s (%d files) -> /usr/bin/claude\n'
                     % (version, kept))


CLAUDE_LAUNCHER = """#!/bin/sh
# There is no riscv64 build of the bundled ripgrep; use Alpine's.
export USE_BUILTIN_RIPGREP=0
# Newer releases are native binaries that do not exist for riscv64.
export DISABLE_AUTOUPDATER=1
# Keep compiled bytecode on disk: compiling the 13 MB bundle dominates startup.
export NODE_COMPILE_CACHE="${NODE_COMPILE_CACHE:-$HOME/.cache/node-compile}"
# Node gives each address 500 ms to connect, then moves on to IPv6, which the VM
# does not have.  While Claude Code starts it is too busy to notice in time that
# IPv4 connected, and reports ETIMEDOUT.
exec node --network-family-autoselection-attempt-timeout=30000 \\
    --dns-result-order=ipv4first --require %s/pyvm-compat.cjs %s/cli.js "$@"
"""

# Edge's Node no longer has buffer.SlowBuffer, which a JWT helper inside this
# older bundle dereferences while loading.
CLAUDE_COMPAT = b"""'use strict';
const buffer = require('buffer');
if (!buffer.SlowBuffer) {
  const SlowBuffer = function (size) { return buffer.Buffer.allocUnsafeSlow(size); };
  SlowBuffer.prototype = Object.create(buffer.Buffer.prototype);
  buffer.SlowBuffer = SlowBuffer;
}
"""


CLAUDE_MOTD = b"""# shown at login: how to get Claude Code going in the VM
if [ -z "$ANTHROPIC_API_KEY" ] && [ ! -e "$HOME/.claude/.credentials.json" ]; then
  echo 'Claude Code is installed.  Set a key and run it:'
  echo '    export ANTHROPIC_API_KEY=sk-ant-...   # then:  claude'
  echo '(needs --net user and about 2 GiB of RAM; starting takes about a minute)'
fi
"""


def inside(member, path=None):
    """Extraction filter: refuse members that would escape the tree.

    Python's own `tar` filter is too strict here -- it rejects symlinks with
    absolute targets, and a root filesystem is full of legitimate ones such as
    /bin/sh -> /bin/busybox, which resolve inside the guest, not the host."""
    raw = member.name
    name = posixpath.normpath(raw)
    if raw.startswith('/') or name in ('', '.', '..') or name.startswith('../'):
        return None
    # Symlink targets use guest-root semantics.  Absolute links are legitimate
    # in a root filesystem, but relative ones must still resolve inside it.
    if member.issym():
        target = member.linkname
        guest_target = posixpath.normpath(
            target.lstrip('/') if target.startswith('/')
            else posixpath.join(posixpath.dirname(name), target))
        if guest_target == '..' or guest_target.startswith('../'):
            return None
    elif member.islnk():
        target = posixpath.normpath(member.linkname)
        if member.linkname.startswith('/') or target == '..' or target.startswith('../'):
            return None
    if member.isdev() or member.isfifo():
        return None
    if path is not None:
        root = os.path.realpath(path)
        dest = os.path.join(root, *name.split('/'))
        # A previous archive member may have installed a symlink.  Refuse any
        # later member that would make tarfile follow it outside the tree.
        check = os.path.dirname(dest) if member.issym() else dest
        try:
            if os.path.commonpath((root, os.path.realpath(check))) != root:
                return None
            if member.islnk():
                link = os.path.join(root, *posixpath.normpath(member.linkname).split('/'))
                if os.path.commonpath((root, os.path.realpath(link))) != root:
                    return None
        except ValueError:
            return None
    return member


def untar(t, tree, members=None):
    members = list(t.getmembers() if members is None else members)
    os.makedirs(tree, exist_ok=True)
    # Check each member immediately before extracting it: an earlier member may
    # have created a symlink that changes where a later path resolves.
    for member in members:
        if inside(member, tree) is None:
            continue
        try:
            t.extract(member, tree, filter=inside)
        except TypeError:                       # Python < 3.12 has no filters
            if inside(member, tree) is not None:
                t.extract(member, tree)


def extract_apk(data, tree):
    """An .apk is concatenated gzip members: metadata (dot-files) then the files."""
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as t:
        untar(t, tree, [m for m in t.getmembers() if not m.name.startswith('.')])


# ---------------------------------------------------------------- root filesystem
def minirootfs_url(mirror, branch, arch):
    """Newest alpine-minirootfs for this branch, with its published sha256."""
    base = '%s/%s/releases/%s/' % (mirror, branch, arch)
    index = fetch(base, 'release list').decode('utf-8', 'replace')
    names = sorted(set(re.findall(r'href="(alpine-minirootfs-[\d.]+-%s\.tar\.gz)"'
                                  % arch, index)),
                   key=lambda n: [int(x) for x in re.findall(r'\d+', n)])
    if not names:
        raise SystemExit('no alpine-minirootfs found at ' + base)
    name = names[-1]
    want = None
    try:
        digest = fetch(base + name + '.sha256', 'checksum').decode().split()
        want = digest[0] if digest else None
    except Exception:
        sys.stderr.write('  (no published sha256 alongside %s)\n' % name)
    return base + name, name, want


def build_tree(tree, a):
    url, name, want = minirootfs_url(a.mirror, a.branch, a.arch)
    tar = fetch(url, '%s (~3 MiB)' % name)
    got = hashlib.sha256(tar).hexdigest()
    if want and got != want:
        raise SystemExit('sha256 mismatch for %s:\n  want %s\n  got  %s' % (name, want, got))
    sys.stderr.write('  sha256 %s %s\n' % (got[:16] + '...', 'verified' if want else '(unchecked)'))
    with tarfile.open(fileobj=io.BytesIO(tar), mode='r:gz') as t:
        untar(t, tree)

    # apk needs its repository list before it runs, so write the configuration
    # first and only then install
    write(tree, 'etc/apk/repositories',
          REPOSITORIES.format(mirror=a.mirror, branch=a.branch).encode())
    write(tree, 'etc/resolv.conf', RESOLV)
    pkgs = []
    if a.pkg:
        pkgs = add_packages(tree, a.pkg, a.mirror, a.branch, a.arch,
                            prefer_apk=not a.unpack)

    # pyvm's own init: mounts, DHCP on eth0, a login shell on the console
    write(tree, 'init', INIT_SCRIPT.encode(), 0o755)
    link(tree, 'sbin/init', '../init')
    write(tree, 'usr/share/udhcpc/default.script', UDHCPC_SCRIPT.encode(), 0o755)
    write(tree, 'etc/inittab', INITTAB)
    write(tree, 'etc/hostname', b'pyvm\n')
    write(tree, 'etc/hosts', HOSTS)
    write(tree, 'etc/resolv.conf', RESOLV)
    for d in ('proc', 'sys', 'dev', 'mnt', 'root'):
        os.makedirs(output_path(tree, d, follow=True), exist_ok=True)
    for extra in a.dir:
        add_tree(DirWriter(tree), extra)
    return pkgs


def run(cmd, what):
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode not in (0, 1):       # e2fsck returns 1 when it fixed something
        raise SystemExit('%s failed:\n%s' % (what, (p.stdout + p.stderr)
                                              .decode('utf-8', 'replace')[-800:]))
    return (p.stdout + p.stderr).decode('utf-8', 'replace')


def tool(name):
    return shutil.which(name) or os.path.join('/sbin', name)


def install_into(image, names, a):
    """Add packages to an existing image, keeping everything already in it.

    The image is rebuilt beside the original and moved into place only once it
    passes a check, so an interrupted run cannot leave a damaged disk."""
    if not os.path.exists(image):
        raise SystemExit('%s does not exist (build one with --ext4 first)' % image)
    size = os.path.getsize(image)
    sys.stderr.write('Adding to %s (%d MiB)\n' % (image, size >> 20))

    # Replay the journal first: debugfs and mke2fs look at the on-disk state, and
    # anything still only in the journal would otherwise be read as stale.
    run([tool('e2fsck'), '-fy', image], 'e2fsck')

    tmp = tempfile.mkdtemp(prefix='pyvm-into-')
    tree = os.path.join(tmp, 'root')
    os.makedirs(tree)
    try:
        sys.stderr.write('  reading the current contents\n')
        run([tool('debugfs'), '-R', 'rdump / ' + tree, image], 'debugfs rdump')
        inner = os.path.join(tree, 'root')       # rdump puts "/" in a subdirectory
        if os.path.isdir(os.path.join(inner, 'etc')):
            tree = inner
        before = sum(len(f) for _, _, f in os.walk(tree))
        add_packages(tree, names, a.mirror, a.branch, a.arch, prefer_apk=not a.unpack)
        after = sum(len(f) for _, _, f in os.walk(tree))

        new = image + '.new'
        if os.path.exists(new):
            os.remove(new)
        sys.stderr.write('  rebuilding the image (%d files, was %d)\n' % (after, before))
        subprocess.run([tool('mke2fs'), '-q', '-t', 'ext4', '-E', 'root_owner=0:0',
                        '-d', tree, new, '%dK' % (size >> 10)], check=True)
        chown_root(new, tree)
        out = run([tool('e2fsck'), '-fn', new], 'e2fsck of the new image')
        if 'UNEXPECTED INCONSISTENCY' in out or 'Fix? no' in out:
            raise SystemExit('the rebuilt image does not check out, keeping the '
                             'original:\n%s' % out[-600:])
        os.replace(new, image)
        sys.stderr.write('  %s updated (%+d files)\n' % (image, after - before))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def output_path(tree, path, follow=False):
    """A staging-tree path whose parents cannot redirect host-side writes."""
    name = posixpath.normpath(path)
    if path.startswith('/') or name in ('', '.', '..') or name.startswith('../'):
        raise SystemExit('unsafe path in root filesystem: %r' % path)
    root = os.path.realpath(tree)
    full = os.path.join(root, *name.split('/'))
    check = os.path.realpath(full if follow else os.path.dirname(full))
    try:
        if os.path.commonpath((root, check)) != root:
            raise SystemExit('path escapes root filesystem through a symlink: %r' % path)
    except ValueError:
        raise SystemExit('unsafe path in root filesystem: %r' % path)
    return full


def write(tree, path, data, mode=0o644):
    full = output_path(tree, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if os.path.lexists(full):
        os.remove(full)
    with open(full, 'wb') as f:
        f.write(data)
    os.chmod(full, mode)


def link(tree, path, target):
    full = output_path(tree, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if os.path.lexists(full):
        os.remove(full)
    os.symlink(target, full)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--ext4', metavar='FILE', help='write an ext4 disk image')
    p.add_argument('--cpio', metavar='FILE', help='write an initramfs instead (no apk writes)')
    p.add_argument('--size', type=int, default=512, help='ext4 image size in MiB (default 512)')
    p.add_argument('--pkg', action='append', default=None,
                   help='package to unpack at build time (repeatable; default: %s)'
                        % ' '.join(DEFAULT_PKGS))
    p.add_argument('--no-pkg', action='store_true', help='bare Alpine, install nothing')
    p.add_argument('--into', metavar='IMAGE',
                   help='add --pkg packages to an existing image instead of building a '
                        'new one; everything already in it is kept')
    p.add_argument('--unpack', action='store_true',
                   help='unpack .apk files directly instead of running apk through '
                        'qemu-user (apk will not record the packages)')
    p.add_argument('--dir', action='append', default=[], help='extra tree to graft in')
    p.add_argument('--claude-code', action='store_true',
                   help='bake Claude Code into the image: Node.js, ripgrep and git from '
                        "Alpine edge, plus the CLI itself, with `claude` on the guest's "
                        'PATH (implies --branch edge; needs an API key and networking to run)')
    p.add_argument('--claude-code-version', default=CLAUDE_CODE_VERSION, metavar='V',
                   help='which Claude Code to bake (default %s, the last pure-JS release; '
                        'later ones are native binaries with no riscv64 build)' % CLAUDE_CODE_VERSION)
    p.add_argument('--branch', default=BRANCH)
    p.add_argument('--arch', default=ARCH)
    p.add_argument('--mirror', default=MIRROR)
    a = p.parse_args()
    if not (a.ext4 or a.cpio or a.into):
        p.error('need --ext4, --cpio or --into')
    if a.into and (a.ext4 or a.cpio):
        p.error('--into builds nothing new, so it cannot be combined with --ext4/--cpio')
    if a.claude_code and a.into:
        p.error('--claude-code builds a fresh image; it cannot be combined with --into')
    a.pkg = [] if a.no_pkg else (a.pkg if a.pkg is not None else list(DEFAULT_PKGS))
    if a.claude_code:
        if a.branch == BRANCH:                  # left at the default: Node is edge-only
            a.branch = CLAUDE_CODE_BRANCH
            sys.stderr.write('  --claude-code: building from Alpine %s (Node.js is packaged '
                             'for %s only there)\n' % (a.branch, a.arch))
        for name in CLAUDE_CODE_PKGS:           # make sure the runtime it needs is present
            if name not in a.pkg:
                a.pkg.append(name)
    if a.into:
        if not a.pkg:
            p.error('--into needs at least one --pkg')
        install_into(a.into, a.pkg, a)
        print('boot it with: python3 -m pyvm -k Image -d %s' % a.into)
        return

    tmp = tempfile.mkdtemp(prefix='pyvm-alpine-')
    try:
        sys.stderr.write('Building an Alpine %s %s root filesystem\n' % (a.branch, a.arch))
        pkgs = build_tree(tmp, a)
        if a.claude_code:
            bake_claude_code(tmp, a.claude_code_version)
        if a.cpio:
            w = CpioWriter()
            add_tree(w, tmp)
            w.chardev('dev/console', 5, 1)
            w.chardev('dev/null', 1, 3, 0o666)
            data = w.finish()
            with open(a.cpio, 'wb') as f:
                f.write(data)
            print('wrote %s (%d KiB)' % (a.cpio, len(data) >> 10))
        if a.ext4:
            mke2fs = shutil.which('mke2fs') or '/sbin/mke2fs'
            if os.path.exists(a.ext4):
                os.remove(a.ext4)
            subprocess.run([mke2fs, '-q', '-t', 'ext4', '-E', 'root_owner=0:0',
                            '-d', tmp, a.ext4, '%dM' % a.size], check=True)
            chown_root(a.ext4, tmp)
            print('wrote %s (%d MiB ext4)' % (a.ext4, a.size))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if pkgs:
        print('preinstalled: %s' % ' '.join(sorted(p['P'][0] for p in pkgs)))
    print('boot it with: python3 -m pyvm -k Image %s %s%s'
          % ('-d' if a.ext4 else '-i', a.ext4 or a.cpio, ' -m 2048' if a.claude_code else ''))
    if a.claude_code:
        print('then inside the guest: export ANTHROPIC_API_KEY=sk-ant-... && claude')
    else:
        print('then inside the guest: apk update && apk add <package>')


if __name__ == '__main__':
    main()

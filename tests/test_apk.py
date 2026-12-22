#!/usr/bin/env python3
"""Check that the guest gets a working apk, and that it installs somewhere safe.

`apk add` in the guest depends on three things being baked into the image and on
a wrapper picking the right --root: the root filesystem itself when it is a disk,
and the mounted /persist when the root is an initramfs in RAM.  Picking wrongly
is quiet and costly -- the install appears to work and is gone at the next
poweroff -- so the decision is tested here, directly.

    python3 tests/test_apk.py [-v]

Everything here is offline and takes a second; tests/boot_linux.py and a real
`apk add` in the VM are what prove the whole path.  Tests needing a binary are
skipped when ./busybox.static or ./apk.static is absent.
"""

import argparse
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
sys.path.insert(0, os.path.join(ROOT, 'tests'))

import mkrootfs                                                 # noqa: E402
import mkalpine                                                 # noqa: E402
from test_applets import cpio_entries                            # noqa: E402

BUSYBOX = os.path.join(ROOT, 'busybox.static')
APK = os.path.join(ROOT, 'apk.static')
KEYS = os.path.join(ROOT, 'apk-keys')
VERBOSE = False
TESTS = []


def test(name, needs=()):
    def deco(fn):
        TESTS.append((name, fn, needs))
        return fn
    return deco


def build(**kw):
    a = types.SimpleNamespace(busybox=BUSYBOX, init=None, dir=[],
                              no_applets=True, applets_made=0,
                              no_apk=False, apk=APK, apk_keys=KEYS,
                              apk_keys_added=0)
    for k, v in kw.items():
        setattr(a, k, v)
    w = mkrootfs.CpioWriter()
    mkrootfs.populate(w, a)
    return dict(cpio_entries(w.finish())), a


# ------------------------------------------------------------------ the image
@test('apk, its keys and the repository list are all in the image', ('busybox', 'apk'))
def t_in_image():
    e, a = build()
    for path in ('sbin/apk.static', 'usr/bin/apk', 'etc/apk/repositories'):
        if path not in e:
            raise AssertionError('%s missing from the image' % path)
    mode, data = e['sbin/apk.static']
    if not data.startswith(b'\x7fELF'):
        raise AssertionError('apk.static is not an ELF binary')
    if not mode & 0o111:
        raise AssertionError('apk.static is not executable (mode %o)' % mode)
    if not e['usr/bin/apk'][0] & 0o111:
        raise AssertionError('the apk wrapper is not executable')
    keys = [k for k in e if k.startswith('etc/apk/keys/') and k.endswith('.pub')]
    if not keys:
        raise AssertionError('no signing keys in the image')
    if a.apk_keys_added != len(keys):
        raise AssertionError('reported %d keys, image has %d'
                             % (a.apk_keys_added, len(keys)))
    if b'dl-cdn.alpinelinux.org' not in e['etc/apk/repositories'][1]:
        raise AssertionError('no Alpine repository configured')
    if VERBOSE:
        print('   apk.static %d KiB, %d keys' % (len(data) >> 10, len(keys)))


@test('/persist exists as a mount point, and /lib for the musl loader', ('busybox',))
def t_mountpoint():
    e, _ = build(no_apk=True)
    for d in ('persist', 'lib'):
        if d not in e:
            raise AssertionError('/%s is not in the image' % d)


@test('--no-apk leaves apk out entirely', ('busybox', 'apk'))
def t_opt_out():
    e, a = build(no_apk=True)
    left = [k for k in e if 'apk' in k and k != 'etc/apk' and k != 'etc/apk/keys']
    if left:
        raise AssertionError('--no-apk still installed %s' % left)
    if a.apk_keys_added:
        raise AssertionError('--no-apk still reported %d keys' % a.apk_keys_added)


@test('a missing apk.static is reported, and the image still builds', ('busybox',))
def t_missing_binary(capture=True):
    e, a = build(apk=os.path.join(ROOT, 'no-such-apk'))
    if 'sbin/apk.static' in e or 'usr/bin/apk' in e:
        raise AssertionError('apk was installed from a file that does not exist')
    if 'bin/busybox' not in e:
        raise AssertionError('the rest of the image went missing with it')


@test('apk is left out when the signing keys are missing', ('busybox', 'apk'))
def t_missing_keys():
    # a half-installed apk would be worse than none: it would fetch an index
    # and then refuse every package in it as untrusted.
    e, _ = build(apk_keys=os.path.join(ROOT, 'no-such-keys'))
    if 'sbin/apk.static' in e or 'usr/bin/apk' in e:
        raise AssertionError('apk was installed without any keys to verify with')


@test('archive extraction cannot escape through names or symlink parents')
def t_safe_untar():
    with tempfile.TemporaryDirectory(prefix='pyvm-untar-outside-') as outside:
        blob = io.BytesIO()
        with tarfile.open(fileobj=blob, mode='w') as t:
            absolute = tarfile.TarInfo('/outside-absolute')
            absolute.size = 1
            t.addfile(absolute, io.BytesIO(b'x'))
            traversal = tarfile.TarInfo('../../outside-parent')
            traversal.size = 1
            t.addfile(traversal, io.BytesIO(b'x'))
            link = tarfile.TarInfo('escape')
            link.type = tarfile.SYMTYPE
            link.linkname = outside
            t.addfile(link)
            through = tarfile.TarInfo('escape/escaped')
            through.size = 1
            t.addfile(through, io.BytesIO(b'x'))
            safe = tarfile.TarInfo('etc/safe')
            safe.size = 2
            t.addfile(safe, io.BytesIO(b'ok'))
        with tempfile.TemporaryDirectory(prefix='pyvm-untar-') as tree:
            with tarfile.open(fileobj=io.BytesIO(blob.getvalue()), mode='r:') as t:
                mkalpine.untar(t, tree)
            if os.path.exists(os.path.join(tree, 'outside-absolute')) \
                    or os.path.exists(os.path.join(tree, 'outside-parent')):
                raise AssertionError('an absolute or parent path was extracted')
            if os.path.exists(os.path.join(outside, 'escaped')):
                raise AssertionError('tar followed a symlink outside the extraction tree')
            with open(os.path.join(tree, 'etc/safe'), 'rb') as f:
                if f.read() != b'ok':
                    raise AssertionError('the safe archive member was not extracted')

            # The builder writes configuration after extraction.  A malicious
            # archive must not be able to redirect those host-side writes.
            os.symlink(outside, os.path.join(tree, 'redirect'))
            try:
                mkalpine.write(tree, 'redirect/escaped-later', b'bad')
            except SystemExit:
                pass
            else:
                raise AssertionError('a post-extraction write followed an outside symlink')
            if os.path.exists(os.path.join(outside, 'escaped-later')):
                raise AssertionError('a builder write escaped the staging tree')
            try:
                mkrootfs.DirWriter(tree).file('redirect/escaped-writer', b'bad')
            except ValueError:
                pass
            else:
                raise AssertionError('DirWriter followed an outside symlink')
            if os.path.exists(os.path.join(outside, 'escaped-writer')):
                raise AssertionError('DirWriter escaped the staging tree')


# ---------------------------------------------------------------- the wrapper
def run_wrapper(mounts, args=('add', 'htop'), persist_db=False):
    """Run the wrapper against a fake /proc/mounts; return (rc, what it ran)."""
    tmp = tempfile.mkdtemp(prefix='pyvm-apk-')
    mfile = os.path.join(tmp, 'mounts')
    with open(mfile, 'w') as f:
        f.write(mounts)
    script = (mkrootfs.APK_WRAPPER
              .replace('/proc/mounts', mfile)
              .replace('exec /sbin/apk.static', 'exec echo RAN'))
    if persist_db:                      # pretend the database already exists
        os.makedirs(os.path.join(tmp, 'persist', 'lib', 'apk', 'db'))
        open(os.path.join(tmp, 'persist', 'lib', 'apk', 'db', 'installed'), 'w').close()
        script = script.replace('"$root/lib/apk/db/installed"',
                                '"%s$root/lib/apk/db/installed"' % tmp)
    path = os.path.join(tmp, 'apk')
    with open(path, 'w') as f:
        f.write(script)
    p = subprocess.run(['sh', path] + list(args), capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


@test('the wrapper is valid shell')
def t_wrapper_syntax():
    with tempfile.NamedTemporaryFile('w', suffix='.sh') as f:
        f.write(mkrootfs.APK_WRAPPER)
        f.flush()
        p = subprocess.run(['sh', '-n', f.name], capture_output=True, text=True)
        if p.returncode:
            raise AssertionError('sh -n: %s' % p.stderr.strip())


@test('the init script is valid shell')
def t_init_syntax():
    with tempfile.NamedTemporaryFile('w', suffix='.sh') as f:
        f.write(mkrootfs.INIT_SCRIPT)
        f.flush()
        p = subprocess.run(['sh', '-n', f.name], capture_output=True, text=True)
        if p.returncode:
            raise AssertionError('sh -n: %s' % p.stderr.strip())


@test('on a disk root, apk installs into / as usual')
def t_disk_root():
    rc, out, err = run_wrapper('/dev/vda / ext4 rw,relatime 0 0\n')
    if rc:
        raise AssertionError('refused a disk root: %s' % err)
    if '--root /' not in out:
        raise AssertionError('did not install into /: %r' % out)
    if '--root /persist' in out:
        raise AssertionError('redirected a disk root to /persist: %r' % out)


@test('on a RAM root, apk installs into the mounted /persist')
def t_ram_root_with_disk():
    rc, out, err = run_wrapper('rootfs / rootfs rw 0 0\n'
                               '/dev/vda /persist ext4 rw,relatime 0 0\n')
    if rc:
        raise AssertionError('refused a mounted /persist: %s' % err)
    if '--root /persist' not in out:
        raise AssertionError('did not install into /persist: %r' % out)


@test('on a RAM root with no disk, apk refuses and says how to fix it')
def t_ram_root_no_disk():
    rc, out, err = run_wrapper('rootfs / rootfs rw 0 0\n')
    if rc == 0:
        raise AssertionError('installed into RAM, where it would be lost: %r' % out)
    if 'RAN' in out:
        raise AssertionError('ran apk anyway: %r' % out)
    for hint in ('./run.sh', '-d disk.img'):
        if hint not in err:
            raise AssertionError('the refusal does not mention %s: %r' % (hint, err))


@test('a fresh root gets --initdb, an established one does not')
def t_initdb():
    _, fresh, _ = run_wrapper('/dev/vda / ext4 rw 0 0\n')
    if '--initdb' not in fresh:
        raise AssertionError('no --initdb for a root with no database: %r' % fresh)
    _, warm, _ = run_wrapper('rootfs / rootfs rw 0 0\n'
                             '/dev/vda /persist ext4 rw 0 0\n', persist_db=True)
    if '--initdb' in warm:
        raise AssertionError('--initdb again on an established database: %r' % warm)


@test('the wrapper passes absolute paths for the keys and the repositories')
def t_absolute_paths():
    # apk resolves these outside --root, so one copy in the image serves both
    # cases; a relative path would be looked for inside the target instead.
    _, out, _ = run_wrapper('/dev/vda / ext4 rw 0 0\n')
    for flag, want in (('--keys-dir', '/etc/apk/keys'),
                       ('--repositories-file', '/etc/apk/repositories')):
        if '%s %s' % (flag, want) not in out:
            raise AssertionError('%s is not %s: %r' % (flag, want, out))


# ------------------------------------------------------------- the init script
@test('init mounts the disk at /persist and makes installs runnable')
def t_init_persist():
    s = mkrootfs.INIT_SCRIPT
    for what, needle in (
            ('mount the disk at /persist', 'mount -t ext4 /dev/vda /persist'),
            ('symlink the musl loader', 'ln -sf /persist/lib/ld-musl-riscv64.so.1'),
            ('put /persist on PATH', '/persist/usr/bin'),
            ('set LD_LIBRARY_PATH', 'export LD_LIBRARY_PATH=/persist/lib')):
        if needle not in s:
            raise AssertionError('init does not %s (looked for %r)' % (what, needle))
    # and it must only do this for a RAM root: a disk root already persists,
    # and /dev/vda is already mounted at /.
    before = s.index('rootdev=$(awk')
    if s.index('mount -t ext4 /dev/vda /persist') < before:
        raise AssertionError('the /persist mount is not inside the RAM-root branch')


def main():
    global VERBOSE
    p = argparse.ArgumentParser()
    p.add_argument('-v', '--verbose', action='store_true')
    VERBOSE = p.parse_args().verbose
    have = {'busybox': os.path.exists(BUSYBOX),
            'apk': os.path.exists(APK) and os.path.isdir(KEYS)}
    missing_hint = {'busybox': 'run `make busybox`', 'apk': 'run `make apk-static`'}

    print('pyvm apk in the guest\n')
    failed = skipped = 0
    for name, fn, needs in TESTS:
        lack = [n for n in needs if not have[n]]
        if lack:
            skipped += 1
            print('  [skip] %s  (no ./%s.static -- %s)'
                  % (name, lack[0], missing_hint[lack[0]]))
            continue
        try:
            fn()
            print('  [PASS] %s' % name)
        except Exception as e:
            failed += 1
            print('  [FAIL] %s\n         %s: %s' % (name, type(e).__name__, e))
            if VERBOSE:
                import traceback
                traceback.print_exc()
    ran = len(TESTS) - skipped
    print('\n  %d/%d passed%s' % (ran - failed, ran,
                                  ', %d skipped' % skipped if skipped else ''))
    print('  RESULT: %s' % ('FAIL' if failed else 'PASS'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())

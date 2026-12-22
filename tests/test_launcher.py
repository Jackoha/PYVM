#!/usr/bin/env python3
"""Check the settings model behind the window: what it finds to boot, what it
starts on, the command line it produces, and saving machines by name.

    python3 tests/test_launcher.py [-v]
"""

import argparse
import contextlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from pyvm import launcher                                       # noqa: E402

VERBOSE = False
TESTS = []


def test(name):
    def deco(fn):
        TESTS.append((name, fn))
        return fn
    return deco


def fresh_menu(tmpcfg):
    """A menu with no saved state, so tests do not depend on past runs."""
    return launcher.Menu('.', probe=launcher.Probe('.', path=tmpcfg))


@test('the default choice is a usable command line, and it parses')
def t_boot(cfg):
    menu = fresh_menu(cfg)
    argv = menu.argv()
    assert argv and not menu.problems(), 'nothing to boot: %s' % menu.problems()
    from pyvm.__main__ import parse_args
    a = parse_args(argv)
    assert a.kernel and os.path.exists(a.kernel), 'kernel %r missing' % a.kernel
    assert a.initrd or a.disk, 'no root filesystem in %r' % argv
    if VERBOSE:
        print('   argv: %s' % ' '.join(argv))


@test('choosing a disk root passes -d, an initramfs passes -i')
def t_root_kind(cfg):
    menu = fresh_menu(cfg)
    root = menu.by_key['root']
    seen = set()
    for _ in range(len(root.options)):
        value = root.value
        argv = menu.argv()
        if value is None:
            assert '-i' not in argv and '-d' not in argv
            seen.add('none')
        else:
            path, kind = value
            flag = '-i' if kind == 'initrd' else '-d'
            assert flag in argv and path in argv, '%s not passed with %s' % (path, flag)
            seen.add(kind)
        root.index = (root.index + 1) % len(root.options)
    assert 'none' in seen, 'the no-root option disappeared'
    if VERBOSE:
        print('   root kinds offered: %s' % ', '.join(sorted(seen)))


@test('a root is ranked by whether it keeps files and has a package manager')
def t_root_rank(cfg):
    best = launcher.root_rank('Alpine 3.20.10, ext4 disk, 512M', 'disk')
    plain = launcher.root_rank('busybox, ext4 disk, 64M', 'disk')
    ram = launcher.root_rank('initramfs (cpio), 1021K', 'initrd')
    assert best < plain < ram, \
        'ranking is wrong: alpine %d, busybox disk %d, initramfs %d' % (best, plain, ram)


@test('the menu starts on a persistent root with apk, not on the initramfs')
def t_default_root(cfg):
    import shutil
    import tempfile
    root = tempfile.mkdtemp(prefix='pyvm-test-')
    try:
        kernel = fake_image(root)
        cpio = os.path.join(root, 'rootfs.cpio')
        with open(cpio, 'wb') as f:                  # a plausible initramfs
            f.write(b'070701' + b'0' * 104 + b'TRAILER!!!\0')

        def menu_for(root):
            return launcher.Menu(root, probe=launcher.Probe(root, path=cfg))

        # only an initramfs: it has to be the choice
        chosen = menu_for(root).by_key['root'].value
        assert chosen and chosen[0] == cpio, 'picked %r, wanted the initramfs' % (chosen,)

        # a disk appears -> it wins, because an initramfs loses your files.
        # describe() is stubbed so the test needs no real ext4 image.
        disk = os.path.join(root, 'alpine.img')
        open(disk, 'wb').close()
        real_discover, real_describe = launcher.discover, launcher.Probe.describe
        launcher.discover = lambda r=root: ([kernel],
                                           [(cpio, 'initrd'), (disk, 'disk')])
        launcher.Probe.describe = lambda self, path, kernel=False: (
            'Alpine 3.20.10, ext4 disk, 512M' if path == disk
            else 'initramfs (cpio), 1K')
        try:
            m = menu_for(root)
            chosen = m.by_key['root'].value
            assert chosen and chosen[0] == disk, 'picked %r, wanted the disk' % (chosen,)
            assert '-d' in m.argv(), 'the disk was not passed as -d: %s' % m.argv()
            # and a busybox disk still beats the initramfs
            launcher.Probe.describe = lambda self, path, kernel=False: (
                'busybox, ext4 disk, 64M' if path == disk else 'initramfs (cpio), 1K')
            chosen = menu_for(root).by_key['root'].value
            assert chosen and chosen[0] == disk, 'picked %r, wanted the disk' % (chosen,)
        finally:
            launcher.discover, launcher.Probe.describe = real_discover, real_describe
    finally:
        shutil.rmtree(root, ignore_errors=True)


@contextlib.contextmanager
def fake_roots(cfg, roots):
    """A menu in a temp directory whose discovered roots are exactly `roots`."""
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix='pyvm-test-')
    try:
        kernel = fake_image(d)
        paths = {}
        for name, kind in roots:
            path = os.path.join(d, name)
            open(path, 'wb').close()
            paths[name] = path
        found = [(paths[n], k) for n, k in roots]
        real_discover, real_describe = launcher.discover, launcher.Probe.describe
        launcher.discover = lambda r=d: ([kernel], found)
        launcher.Probe.describe = lambda self, path, kernel=False: (
            'Linux 9.9.9, 1M' if kernel else
            'initramfs (cpio), 4M' if path.endswith('.cpio') else
            'Alpine 3.20.10, ext4 disk, 512M' if 'alpine' in path else
            'busybox, ext4 disk, 64M')
        try:
            yield launcher.Menu(d, probe=launcher.Probe(d, path=cfg)), paths
        finally:
            launcher.discover, launcher.Probe.describe = real_discover, real_describe
    finally:
        shutil.rmtree(d, ignore_errors=True)


def select(menu, key, match):
    """Move a Pick to the first option whose value mentions `match`."""
    f = menu.by_key[key]
    for i, (v, _) in enumerate(f.options):
        text = v[0] if isinstance(v, tuple) else v
        if isinstance(text, str) and match in text:
            f.index = i
            return v
    raise AssertionError('no %s option matching %r' % (key, match))


THREE_ROOTS = [('rootfs.cpio', 'initrd'), ('disk.img', 'disk'), ('alpine.img', 'disk')]


@test('an initramfs root gets a disk attached, so apk has somewhere to install')
def t_persist_attached(cfg):
    with fake_roots(cfg, THREE_ROOTS) as (menu, paths):
        select(menu, 'root', 'rootfs.cpio')
        argv = menu.argv()
        assert '-i' in argv and paths['rootfs.cpio'] in argv, argv
        assert '-d' in argv, 'nothing attached for /persist: %s' % argv
        assert paths['disk.img'] in argv, 'attached the wrong disk: %s' % argv
        select(menu, 'root', 'alpine.img')          # a disk root needs no second disk
        argv = menu.argv()
        assert argv.count('-d') == 1 and paths['alpine.img'] in argv, argv
        if VERBOSE:
            print('   %s' % ' '.join(argv))


@test('settings are saved and restored; ones that no longer exist are ignored')
def t_persist(cfg):
    menu = fresh_menu(cfg)
    menu.by_key['mem'].index = 0
    saved = dict(menu.snapshot(), stats=True, append='quiet', persist=None)
    menu.probe.save(saved, {'old': saved})           # as an earlier version wrote it
    again = launcher.Menu('.', probe=launcher.Probe('.', path=cfg))
    assert again.by_key['mem'].value == launcher.MEM_CHOICES[0], 'memory not restored'
    assert 'old' in again.load_vm('old'), 'a VM saved by an earlier version did not open'


@test('a VM can be named, reopened in a later session, and deleted')
def t_named_vm(cfg):
    # Save the current settings under a name, with a distinctive memory size.
    menu = fresh_menu(cfg)
    menu.by_key['mem'].index = 0
    msg = menu.save_vm('tiny')
    assert 'tiny' in msg, 'save gave no confirmation: %r' % msg
    assert 'tiny' in menu.vms, 'the VM was not recorded'
    # It is in the selector, and selecting it is a no-op for settings already set.
    assert any(v == 'tiny' for v, _ in menu.vm_field.options), 'not offered in the menu'

    # A brand-new menu (as if next session) sees it and can open it, which must
    # restore the settings that were saved -- not the current defaults.
    again = launcher.Menu('.', probe=launcher.Probe('.', path=cfg))
    assert 'tiny' in again.vms, 'the VM did not persist to disk'
    again.by_key['mem'].index = 3                       # drift away from the saved size
    msg = again.load_vm('tiny')
    assert 'tiny' in msg, 'open gave no confirmation: %r' % msg
    assert again.current_vm == 'tiny', 'the open VM is not remembered'
    assert again.by_key['mem'].value == launcher.MEM_CHOICES[0], 'memory not restored'

    # Deleting it removes it from the file and the selector.
    again.delete_vm('tiny')
    assert 'tiny' not in again.vms, 'delete did not forget the VM'
    third = launcher.Menu('.', probe=launcher.Probe('.', path=cfg))
    assert 'tiny' not in third.vms, 'the delete did not reach disk'
    if VERBOSE:
        print('   saved, reopened in a fresh menu, then deleted "tiny"')


# ------------------------------------------------------- fetching a kernel
def fake_image(directory, version='9.9.9'):
    """A file that `discover` will accept as a kernel image."""
    path = os.path.join(directory, 'Image-%s' % version)
    banner = ('Linux version %s (pyvm@test) (test) #1 Mon Jan 1 00:00:00 UTC 2024'
              % version).encode()
    with open(path, 'wb') as f:
        f.write(b'\0' * 4096)
        f.write(banner + b'\0')
        f.write(b'\0' * (1 << 19))          # over discover()'s size floor
    return path


def main():
    global VERBOSE
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-v', '--verbose', action='store_true')
    a = p.parse_args()
    VERBOSE = a.verbose
    cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.launcher-test.json')
    failed = 0
    print('pyvm boot menu\n')
    try:
        for name, fn in TESTS:
            if os.path.exists(cfg):
                os.remove(cfg)
            try:
                fn(cfg)
                print('  [PASS] %s' % name)
            except Exception as e:
                failed += 1
                print('  [FAIL] %s\n         %s: %s' % (name, type(e).__name__, e))
                if VERBOSE:
                    import traceback
                    traceback.print_exc()
    finally:
        if os.path.exists(cfg):
            os.remove(cfg)
    print('\n  %d/%d passed' % (len(TESTS) - failed, len(TESTS)))
    print('  RESULT: %s' % ('PASS' if not failed else 'FAIL'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())

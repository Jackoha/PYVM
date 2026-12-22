#!/usr/bin/env python3
"""Check the desktop launcher without a human: build the window, click things,
and confirm it hands back the right command line.

The window is driven headlessly -- constructed, updated once so every widget is
realised, then poked through the same methods its buttons call.  It needs Tk and
a display; where there is none (CI, a plain SSH session) the whole suite reports
SKIP rather than failing, because there is simply nothing to drive.

    python3 tests/test_gui.py [-v]
"""

import argparse
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from pyvm import gui, launcher, snapshot            # noqa: E402

VERBOSE = False
TESTS = []


def test(name):
    def deco(fn):
        TESTS.append((name, fn))
        return fn
    return deco


def fake_kernel(directory, version='9.9.9'):
    path = os.path.join(directory, 'Image-%s' % version)
    banner = ('Linux version %s (pyvm@test) (test) #1 Mon Jan 1 00:00:00 UTC 2024'
              % version).encode()
    with open(path, 'wb') as f:
        f.write(b'\0' * 4096)
        f.write(banner + b'\0')
        f.write(b'\0' * (1 << 19))
    return path


def fake_initrd(directory):
    path = os.path.join(directory, 'rootfs.cpio')
    with open(path, 'wb') as f:
        f.write(b'070701' + b'\0' * 1024)          # cpio magic so discover() takes it
    return path


def fake_snapshot(root, name, mem=256, note='a note'):
    d = os.path.join(snapshot.snap_root(root), name)
    os.makedirs(d, exist_ok=True)
    meta = {'format': 1, 'name': name, 'created': 1000.0, 'created_str': '2026-01-01 00:00:00',
            'mem_mb': mem, 'net': 'user', 'kernel': 'Image', 'has_disk': False,
            'disk_src': '', 'insns': 0, 'note': note}
    with open(os.path.join(d, 'meta.json'), 'w') as f:
        json.dump(meta, f)


def new_app(root):
    app = gui.App(root)
    app.win.update()                               # realise every widget once
    return app


@test('the window builds, lists frozen machines, and Resume hands back --resume')
def t_resume(root):
    fake_kernel(root)
    fake_initrd(root)
    fake_snapshot(root, 'yesterday')
    app = new_app(root)
    try:
        cards = app.snaplist.winfo_children()
        assert cards, 'the snapshot was not shown as a card'
        app._resume('yesterday')
        assert app.result == ['--resume', 'yesterday'], 'Resume gave %r' % app.result
    finally:
        try:
            app.win.destroy()
        except Exception:
            pass
    if VERBOSE:
        print('   Resume -> %r' % app.result)


@test('Boot hands back a command line that parses and names the chosen images')
def t_boot(root):
    kpath = fake_kernel(root)
    fake_initrd(root)
    app = new_app(root)
    try:
        app._boot()
        argv = app.result
    finally:
        try:
            app.win.destroy()
        except Exception:
            pass
    assert argv, 'Boot produced no argv'
    from pyvm.__main__ import parse_args
    a = parse_args(argv)
    assert a.kernel and os.path.basename(a.kernel).startswith('Image'), 'kernel wrong: %r' % argv
    assert a.initrd or a.disk, 'no root filesystem in %r' % argv
    if VERBOSE:
        print('   Boot -> %s' % ' '.join(argv))


@test('saving a VM in the window records it for next time')
def t_save_vm(root):
    fake_kernel(root)
    fake_initrd(root)
    app = new_app(root)
    try:
        msg = app.menu.save_vm('workbench')
        assert 'workbench' in msg and 'workbench' in app.menu.vms, 'VM not saved'
    finally:
        try:
            app.win.destroy()
        except Exception:
            pass
    again = launcher.Probe(root)
    assert 'workbench' in again.vms(), 'the saved VM did not reach disk'
    if VERBOSE:
        print('   saved VM persisted across a fresh Probe')


def main():
    global VERBOSE
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-v', '--verbose', action='store_true')
    VERBOSE = p.parse_args().verbose

    print('pyvm desktop launcher\n')
    if not gui.available():
        print('  [SKIP] no Tk/display here -- nothing to drive')
        print('  RESULT: PASS')
        return 0
    failed = 0
    for name, fn in TESTS:
        root = tempfile.mkdtemp(prefix='pyvm-gui-')
        try:
            fn(root)
            print('  [PASS] %s' % name)
        except Exception as e:
            failed += 1
            print('  [FAIL] %s\n         %s: %s' % (name, type(e).__name__, e))
            if VERBOSE:
                import traceback
                traceback.print_exc()
        finally:
            shutil.rmtree(root, ignore_errors=True)
    print('\n  %d/%d passed' % (len(TESTS) - failed, len(TESTS)))
    print('  RESULT: %s' % ('PASS' if not failed else 'FAIL'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())

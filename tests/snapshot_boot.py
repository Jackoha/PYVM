#!/usr/bin/env python3
"""Prove the freeze is a real memory snapshot: boot, leave a mark that lives only
in RAM, freeze, then -- in a *separate process* -- thaw into a brand-new machine
and find the mark still there.

The root filesystem is an initramfs, which lives entirely in RAM.  A file
written there would not survive a reboot, so if it is still readable after a
freeze and a thaw in a fresh process, the whole of RAM (and the shell waiting at
its prompt) was genuinely frozen and restored, not rebooted.

    python3 tests/snapshot_boot.py --kernel Image --initrd rootfs.cpio

The two phases run as child processes, the way real use does (freeze in one
session, `--resume` in another), which also keeps them from sharing the GIL.
Exit status 0 if the mark survived.  This boots Linux once, so it is slow.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from pyvm import snapshot                              # noqa: E402
from pyvm.console import BufferConsole                 # noqa: E402
from pyvm.machine import Machine                       # noqa: E402

PROMPT = b'# '
ANSI = re.compile(rb'\x1b\[[0-9;?]*[a-zA-Z]')


def wait_for(con, token, start, timeout):
    end = time.time() + timeout
    while time.time() < end:
        i = con.output.find(token, start)
        if i >= 0:
            return i + len(token)
        time.sleep(0.05)
    return -1


def run_thread(m):
    t = threading.Thread(target=m.run, daemon=True)
    t.start()
    return t


def do_freeze(a):
    """Boot, write a RAM-only marker, freeze, print 'SNAP <name>' and 'TOKEN <t>'."""
    con = BufferConsole()
    m = Machine(con, mem_mb=a.mem)
    m.boot_linux(open(a.kernel, 'rb').read(), open(a.initrd, 'rb').read(),
                 'console=ttyS0 earlycon=sbi')
    m.snap_meta = {'root': a.root, 'net': '', 'kernel': a.kernel}
    run_thread(m)

    pos = wait_for(con, PROMPT, 0, a.timeout)
    if pos < 0:
        return 'guest never reached a shell prompt'
    token = 'ram-only-%d' % (time.time() * 1000)
    con.feed(('echo %s > /ram-mark; echo MARKED\n' % token).encode())
    pos = wait_for(con, b'MARKED', pos, a.timeout)
    if pos < 0:
        return 'could not write the marker in the guest'
    # Wait for the shell to come back to a clean prompt, so the freeze catches the
    # hart idle at the prompt rather than mid-command.
    if wait_for(con, PROMPT, pos, a.timeout) < 0:
        return 'the shell did not return to its prompt before the freeze'
    time.sleep(0.5)

    con.snapshot_requested = True
    con.event.set()
    end = time.time() + a.timeout
    while m.last_snapshot is None and time.time() < end:
        time.sleep(0.05)
    con.quit_requested = True
    con.event.set()
    time.sleep(0.3)
    if m.last_snapshot is None:
        return 'the freeze never completed'
    print('SNAP %s' % m.last_snapshot)
    print('TOKEN %s' % token)
    return None


def do_resume(a):
    """Thaw the snapshot and read the marker back; exit 0 only if it matches."""
    con = BufferConsole()
    m = Machine(con, mem_mb=a.mem)
    snapshot.restore_into(m, a.root, a.snap)
    run_thread(m)
    time.sleep(1.5)                       # let the resumed hart settle into idle
    start = len(con.output)
    # Read the marker back.  We wait for the token itself, which appears only in
    # cat's output -- never in the echoed command -- so the match means the
    # resumed shell actually ran the command, not merely echoed our keystrokes.
    con.feed(b'cat /ram-mark\n')
    con.event.set()
    end = wait_for(con, a.token.encode(), start, a.timeout)
    got = ANSI.sub(b'', bytes(con.output[start:end if end > 0 else len(con.output)]))
    con.quit_requested = True
    con.event.set()
    print('resumed guest said: %r' % got.replace(b'\r', b'').strip()[:80].decode('utf-8', 'replace'))
    return None if end > 0 else 'the marker was gone after the thaw'


def orchestrate(a):
    """Run the two phases as child processes and report."""
    here = os.path.abspath(__file__)
    base = [sys.executable, here, '--kernel', a.kernel, '--initrd', a.initrd,
            '--mem', str(a.mem), '--timeout', str(a.timeout), '--root', a.root]

    print('==== boot, write a RAM-only marker, freeze  (child process)')
    p = subprocess.run(base + ['--phase', 'freeze'], capture_output=True, text=True)
    sys.stderr.write(p.stderr)
    snap = token = None
    for line in p.stdout.splitlines():
        if line.startswith('SNAP '):
            snap = line[5:].strip()
        elif line.startswith('TOKEN '):
            token = line[6:].strip()
    if p.returncode != 0 or not snap or not token:
        print('     freeze phase failed:\n%s' % p.stdout)
        return 1
    print('     wrote %s and froze as "%s"' % (token, snap))

    print('==== thaw into a fresh process, read the marker back')
    p = subprocess.run(base + ['--phase', 'resume', '--snap', snap, '--token', token],
                       capture_output=True, text=True)
    sys.stderr.write(p.stderr)
    sys.stdout.write('     ' + p.stdout.replace('\n', '\n     ').rstrip() + '\n')
    kept = p.returncode == 0
    print('\n  RESULT: %s' % ('PASS' if kept else 'FAIL'))
    return 0 if kept else 1


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--kernel', default='Image')
    p.add_argument('--initrd', default='rootfs.cpio')
    p.add_argument('--mem', type=int, default=128)
    p.add_argument('--timeout', type=int, default=400)
    p.add_argument('--root', default=None)
    p.add_argument('--phase', choices=('freeze', 'resume'))
    p.add_argument('--snap')
    p.add_argument('--token', default='')
    a = p.parse_args()

    if a.phase is None:
        a.root = tempfile.mkdtemp(prefix='pyvm-snapboot-')
        try:
            return orchestrate(a)
        finally:
            import shutil
            shutil.rmtree(a.root, ignore_errors=True)

    err = do_freeze(a) if a.phase == 'freeze' else do_resume(a)
    if err:
        sys.stderr.write('snapshot_boot %s: %s\n' % (a.phase, err))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

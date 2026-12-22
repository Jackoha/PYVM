"""Freeze a running machine to disk, and thaw it back exactly where it stopped.

A snapshot is a *frozen machine*, not a saved configuration: it holds the whole
of guest RAM, every CPU and CSR register, each device's registers, and a copy of
the disk image as it stood at that instant.  Resuming rebuilds the board and
blits all of that back, so the guest carries on from the very next instruction --
RAM-only state (a file in tmpfs, a process mid-run) survives, which a reboot
could never do.

Layout, one directory per snapshot under `.pyvm-snapshots/`:

    <name>/meta.json     what it is: memory size, network, kernel, when, a note
    <name>/state.json    CPU + device registers (Machine.capture_state)
    <name>/ram.gz        guest RAM, gzip-compressed (mostly zeros, so it shrinks)
    <name>/disk.gz       the disk image at freeze time, if the VM had one
    <name>/disk.img      that disk, unpacked -- the resumed VM reads and writes
                         this copy, so the original image is never touched

The host sockets behind the network cannot be frozen, so a resumed VM starts
with a fresh NAT: open connections are gone, exactly as if the cable had been
unplugged and plugged back in.  Everything inside the guest is intact.
"""

import gzip
import json
import os
import shutil
import time

FORMAT = 1
SNAP_DIR = '.pyvm-snapshots'


def snap_root(root='.'):
    return os.path.join(root, SNAP_DIR)


def _dir(root, name):
    return os.path.join(snap_root(root), name)


def valid_name(name):
    """A snapshot name must be a single tidy path component."""
    name = (name or '').strip()
    return name and name not in ('.', '..') and '/' not in name and '\\' not in name


def auto_name(root='.'):
    """A timestamped name that is not already taken (for the freeze hotkey)."""
    base = time.strftime('snap-%Y%m%d-%H%M%S')
    name, n = base, 2
    while os.path.exists(_dir(root, name)):
        name = '%s-%d' % (base, n)
        n += 1
    return name


# ---------------------------------------------------------------- writing
def save(machine, name, root='.', net_spec='', kernel='', note=''):
    """Freeze `machine` under `name`.  Returns the snapshot's metadata dict.

    Written to a temporary directory and renamed into place, so an interrupted
    freeze never leaves a half-written snapshot that looks resumable."""
    if not valid_name(name):
        raise ValueError('bad snapshot name %r' % name)
    final = _dir(root, name)
    tmp = final + '.part'
    shutil.rmtree(tmp, ignore_errors=True)
    # Guest RAM holds whatever the guest had in memory -- keys, passwords -- so
    # nobody else on the host may read it.
    os.makedirs(snap_root(root), mode=0o700, exist_ok=True)
    os.chmod(snap_root(root), 0o700)
    os.mkdir(tmp, 0o700)

    disk = getattr(machine, 'disk', None)
    disk_path = getattr(disk, 'path', None) if disk is not None else None
    meta = {
        'format': FORMAT,
        'name': name,
        'created': time.time(),
        'created_str': time.strftime('%Y-%m-%d %H:%M:%S'),
        'mem_mb': machine.ram_size >> 20,
        'ram_size': machine.ram_size,
        'net': net_spec,
        'kernel': kernel,
        'has_disk': disk_path is not None,
        'disk_src': disk_path or '',
        'insns': getattr(machine, 'stats_insns', 0),
        'note': note,
    }
    with open(os.path.join(tmp, 'state.json'), 'w') as f:
        json.dump(machine.capture_state(), f)
    with gzip.open(os.path.join(tmp, 'ram.gz'), 'wb', compresslevel=6) as g:
        g.write(machine.ram)                     # mmap supports the buffer protocol
    if disk_path is not None:
        if disk.fd >= 0 and not disk.readonly:
            try:
                os.fsync(disk.fd)                # the guest's writes reach the file first
            except OSError:
                pass
        with open(disk_path, 'rb') as src, \
                gzip.open(os.path.join(tmp, 'disk.gz'), 'wb', compresslevel=6) as g:
            shutil.copyfileobj(src, g, 1 << 20)
    with open(os.path.join(tmp, 'meta.json'), 'w') as f:
        json.dump(meta, f, indent=1)

    shutil.rmtree(final, ignore_errors=True)
    os.replace(tmp, final)
    return meta


# ---------------------------------------------------------------- reading
def load_meta(root, name):
    with open(os.path.join(_dir(root, name), 'meta.json')) as f:
        return json.load(f)


def exists(root, name):
    return os.path.isfile(os.path.join(_dir(root, name), 'meta.json'))


def list_snaps(root='.'):
    """Every readable snapshot, newest first."""
    out = []
    base = snap_root(root)
    try:
        names = os.listdir(base)
    except OSError:
        return out
    for name in names:
        if name.endswith('.part'):
            continue
        try:
            meta = load_meta(root, name)
        except (OSError, ValueError):
            continue
        meta['name'] = name                      # trust the directory, not the file
        meta['dir'] = _dir(root, name)
        out.append(meta)
    out.sort(key=lambda m: m.get('created', 0), reverse=True)
    return out


def working_disk(root, name):
    """Unpack this snapshot's frozen disk to a file the resumed VM can use, and
    return its path (None when the snapshot had no disk).  The copy lives in the
    snapshot directory, so resuming never disturbs the original image.

    The copy is written fresh on every call: a snapshot is immutable, so each
    resume starts from exactly the disk that was frozen, even if an earlier
    resumed session wrote to its working copy.  To keep such changes, freeze
    again -- that captures the working copy into a new snapshot."""
    d = _dir(root, name)
    packed = os.path.join(d, 'disk.gz')
    if not os.path.exists(packed):
        return None
    out = os.path.join(d, 'disk.img')
    tmp = out + '.part'
    with gzip.open(packed, 'rb') as g, open(tmp, 'wb') as f:
        shutil.copyfileobj(g, f, 1 << 20)
    os.replace(tmp, out)
    return out


def restore_into(machine, root, name):
    """Load this snapshot's RAM and registers into a freshly built Machine."""
    d = _dir(root, name)
    with gzip.open(os.path.join(d, 'ram.gz'), 'rb') as g:
        data = g.read(machine.ram_size + 1)      # never inflate more than fits
    if len(data) != machine.ram_size:
        raise ValueError('snapshot RAM does not match the machine (%d bytes)'
                         % machine.ram_size)
    machine.ram[:] = data
    with open(os.path.join(d, 'state.json')) as f:
        machine.apply_state(json.load(f))


# ---------------------------------------------------------------- managing
def delete(root, name):
    if not valid_name(name):
        raise ValueError('bad snapshot name %r' % name)
    shutil.rmtree(_dir(root, name), ignore_errors=True)


def rename(root, old, new):
    if not (valid_name(old) and valid_name(new)):
        raise ValueError('bad snapshot name')
    src, dst = _dir(root, old), _dir(root, new)
    if os.path.exists(dst):
        raise ValueError('a snapshot named %r already exists' % new)
    os.rename(src, dst)
    try:                                         # keep the name inside in step
        meta = load_meta(root, new)
        meta['name'] = new
        with open(os.path.join(dst, 'meta.json'), 'w') as f:
            json.dump(meta, f, indent=1)
    except (OSError, ValueError):
        pass

"""What there is to boot, and the settings chosen for it.

This is the model behind the window in gui.py.  It finds the kernels and root
filesystems lying around, reads the Linux version out of each kernel and the
distribution out of each disk image, and turns a choice into an ordinary
argument list for the command line parser.

Probing an image costs a `debugfs` call, so results are cached in
`.pyvm-launcher.json` next to the images, together with the last choice made.

The same file keeps *named VMs*.  A named VM is only a saved configuration, so
what it remembers between boots is whatever its root filesystem remembers: one
that boots a disk image still has your files, one on an initramfs only its
settings.  (A machine frozen while running is a snapshot: see snapshot.py.)
"""

import json
import os
import re
import shutil
import struct
import subprocess

CONFIG = '.pyvm-launcher.json'
VM_KEY = '__vm__'          # the Saved VM selector's key; never part of a snapshot
MEM_CHOICES = [64, 128, 256, 512, 1024, 2048]
NET_CHOICES = [
    ('user', 'NAT gateway in Python, no privileges needed'),
    ('user,hostfwd=tcp::8080-:5000', 'NAT plus host :8080 -> guest :5000'),
    ('none', 'no network device at all'),
    ('tap,ifname=pyvm0', 'bridge to a host TAP device (needs one made for you)'),
]
KERNEL_PATTERNS = ('Image', 'Image-*', 'vmlinux', '*.elf')
INITRD_PATTERNS = ('*.cpio', '*.cpio.gz', 'initramfs*', 'rootfs*')
DISK_PATTERNS = ('*.img', '*.ext4', '*.qcow')     # qcow is listed so we can refuse it clearly

EXT4_MAGIC = 0xEF53


# ---------------------------------------------------------------- image probing
def human(n):
    for unit in ('B', 'K', 'M', 'G'):
        if n < 1024 or unit == 'G':
            return '%d%s' % (n, unit) if unit == 'B' else '%.0f%s' % (n, unit)
        n /= 1024.0


def kernel_banner(path, limit=12 << 20):
    """The `Linux version ...` string a kernel image carries, or None.

    A riscv `Image` is not compressed, so the banner is simply sitting in it as
    plain text; an ELF `vmlinux` has it too."""
    try:
        with open(path, 'rb') as f:
            blob = f.read(limit)
    except OSError:
        return None
    # A kernel carries the banner more than once -- one copy is the template
    # without the build number -- so take the most informative occurrence.
    best = None
    start = 0
    while True:
        i = blob.find(b'Linux version ', start)
        if i < 0:
            break
        start = i + 14
        end = blob.find(b'\0', i, i + 400)
        text = blob[i:end if end > i else i + 400].decode('utf-8', 'replace')
        m = re.match(r'Linux version (\S+)', text)
        if not m:
            continue
        # the build number and date follow the compiler blurb, which itself has
        # nested parentheses, so they are easier to find on their own
        b = re.search(r'(#\d+)\s+\w{3}\s+(\w{3}\s+\d+)', text)
        label = ' '.join(x for x in ('Linux', m.group(1),
                                     ' '.join(b.groups()) if b else '') if x)
        if best is None or len(label) > len(best):
            best = label
        if b:
            break
    return best


def fs_kind(path):
    """Identify a root filesystem image by its magic numbers."""
    try:
        with open(path, 'rb') as f:
            head = f.read(6)
            f.seek(0x438)
            sb = f.read(2)
    except OSError:
        return None
    if head[:6] == b'070701':
        return 'cpio'
    if head[:2] == b'\x1f\x8b':
        return 'cpio.gz'
    if head[:4] == b'\x7fELF':
        return 'elf'
    if len(sb) == 2 and struct.unpack('<H', sb)[0] == EXT4_MAGIC:
        return 'ext4'
    return None


def ext4_release(path):
    """The distribution on an ext4 image, read with debugfs when available."""
    debugfs = shutil.which('debugfs') or '/sbin/debugfs'
    if not os.path.exists(debugfs):
        return None
    def cat(name):
        try:
            p = subprocess.run([debugfs, '-R', 'cat ' + name, path],
                               capture_output=True, timeout=10)
            return p.stdout.decode('utf-8', 'replace').strip()
        except (OSError, subprocess.SubprocessError):
            return ''
    text = cat('/etc/alpine-release')
    if text and re.match(r'^\d', text):
        return 'Alpine ' + text.split()[0]
    text = cat('/etc/os-release')
    m = re.search(r'^PRETTY_NAME="?([^"\n]+)', text, re.M)
    if m:
        return m.group(1)
    if 'busybox' in cat('/init').lower():
        return 'busybox'
    return None


class Probe:
    """Describes images, caching what is expensive to work out."""

    def __init__(self, root='.', path=None):
        self.root = root
        self.path = path or os.path.join(root, CONFIG)
        self.data = {}
        try:
            with open(self.path) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            pass
        self.cache = self.data.setdefault('probe', {})

    def save(self, settings=None, vms=None):
        if settings is not None:
            self.data['last'] = settings
        if vms is not None:
            self.data['vms'] = vms
        try:
            with open(self.path, 'w') as f:
                json.dump(self.data, f, indent=1, sort_keys=True)
        except OSError:
            pass                     # a read-only directory is not worth failing over

    def last(self):
        return self.data.get('last') or {}

    def vms(self):
        """The named VMs saved here, a mapping of name -> settings snapshot."""
        saved = self.data.get('vms')
        return dict(saved) if isinstance(saved, dict) else {}

    def describe(self, path, kernel=False):
        """A one-line description of an image, from the cache when possible."""
        try:
            st = os.stat(path)
        except OSError:
            return '(missing)'
        key = '%s|%d|%d|%d' % (os.path.basename(path), st.st_size, int(st.st_mtime), kernel)
        if key in self.cache:
            return self.cache[key]
        if kernel:
            text = kernel_banner(path) or 'unrecognised kernel'
        else:
            kind = fs_kind(path)
            if kind is None:
                text = 'unknown format'
            elif kind.startswith('cpio'):
                text = 'initramfs (%s)' % kind
            elif kind == 'ext4':
                text = ', '.join(x for x in (ext4_release(path), 'ext4 disk') if x)
            else:
                text = kind
        text = '%s, %s' % (text, human(st.st_size))
        self.cache[key] = text
        return text


def discover(root='.'):
    """-> (kernels, roots).  A root is (path, kind) with kind 'initrd' or 'disk'."""
    import glob
    def find(patterns):
        out = []
        for pat in patterns:
            for p in sorted(glob.glob(os.path.join(root, pat))):
                if os.path.isfile(p) and p not in out:
                    out.append(p)
        return out
    kernels = [p for p in find(KERNEL_PATTERNS)
               if fs_kind(p) in (None, 'elf') and os.path.getsize(p) > 1 << 18]
    roots = []
    for p in find(INITRD_PATTERNS):
        if (fs_kind(p) or '').startswith('cpio'):
            roots.append((p, 'initrd'))
    for p in find(DISK_PATTERNS):
        if fs_kind(p) == 'ext4':
            roots.append((p, 'disk'))
    return kernels, roots


# ---------------------------------------------------------------- settings model
class Pick:
    """One setting: a list of (value, detail) pairs and the one chosen.
    `key` names it in the saved configuration."""

    def __init__(self, key, options, index=0, fmt=None):
        self.key = key
        self.options = list(options)
        self.index = min(index, max(0, len(self.options) - 1))
        self.fmt = fmt

    @property
    def value(self):
        return self.options[self.index][0] if self.options else None

    def load(self, saved):
        for i, (v, _) in enumerate(self.options):
            if v == saved:
                self.index = i
                return

    def dump(self):
        return self.value


def root_rank(description, kind):
    """How good a default a root filesystem is; lower wins.

    Two things make the difference between a VM you can use and one you only
    look at: it has to keep what you did, and it has to be able to install
    things.  So a disk image beats an initramfs (which is RAM and is gone at
    poweroff), and a disk with a distribution on it beats a bare busybox one
    (no package manager).  `description` is what Probe.describe() returned,
    e.g. 'Alpine 3.20.10, ext4 disk, 512M' or 'busybox, ext4 disk, 64M'.
    """
    if kind != 'disk':
        return 2
    return 1 if 'busybox' in description.lower() else 0


class Menu:
    """The current choice, and the saved ones."""

    def __init__(self, root='.', probe=None):
        self.root = root
        self.probe = probe or Probe(root)
        kernels, roots = discover(root)
        kopts = self.kernel_options(kernels)
        ropts = [(None, 'no root filesystem (the kernel will panic)')]
        ranks = []
        for path, kind in roots:
            tag = 'initramfs, in RAM: changes are lost' if kind == 'initrd' \
                else 'disk: changes are saved'
            desc = self.probe.describe(path)
            ropts.append(((path, kind), '%s  --  %s' % (desc, tag)))
            ranks.append((root_rank(desc, kind), len(ropts) - 1))
        # start on the most useful root found rather than the first one: one
        # that keeps the guest's files, and that has a package manager
        default_root = min(ranks)[1] if ranks else 0
        # An initramfs root is RAM: nothing written to it outlasts the poweroff,
        # and apk refuses to install into it.  So disk.img, when there is one,
        # goes along and the guest mounts it at /persist.
        self.persist = next((p for p, kind in roots if kind == 'disk'
                             and os.path.basename(p) == 'disk.img'), None)
        self.fields = [
            Pick('kernel', kopts),
            Pick('root', ropts, index=default_root),
            Pick('mem', [(m, '') for m in MEM_CHOICES], index=MEM_CHOICES.index(256),
                 fmt=lambda m: '%d MiB' % m),
            Pick('net', NET_CHOICES),
        ]
        self.by_key = {f.key: f for f in self.fields}
        # Named VMs: a saved configuration you can give a name and reopen later.
        # The selector is a row of its own, above the settings it stands for, and
        # deliberately kept out of `self.fields` so it never joins a snapshot.
        self.vms = self.probe.vms()
        self.current_vm = None
        self.vm_field = Pick(VM_KEY, self._vm_options())
        self.restore(self.probe.last())

    # ------------------------------------------------------------ images
    def kernel_options(self, kernels=None):
        if kernels is None:
            kernels = discover(self.root)[0]
        return [(k, self.probe.describe(k, kernel=True)) for k in kernels]

    # ------------------------------------------------------------ persistence
    def restore(self, saved):
        for key, value in (saved or {}).items():
            f = self.by_key.get(key)
            if f is None:
                continue
            if key == 'root' and isinstance(value, list):
                value = tuple(value)
            f.load(value)

    def snapshot(self):
        return {f.key: f.dump() for f in self.fields}

    # ------------------------------------------------------------ named VMs
    def _vm_summary(self, name):
        """A one-line reminder of what a saved VM boots."""
        s = self.vms.get(name) or {}
        root = s.get('root')
        if isinstance(root, (list, tuple)) and root and root[0]:
            where = os.path.basename(root[0])
        else:
            where = 'no root filesystem'
        return 'open "%s"  --  %s, %s MiB' % (name, where, s.get('mem', '?'))

    def _vm_options(self):
        opts = [(None, 'current settings (not a saved VM)')]
        for name in sorted(self.vms):
            opts.append((name, self._vm_summary(name)))
        return opts

    def _refresh_vms(self, select=None):
        """Rebuild the selector after the set of saved VMs changed."""
        self.vm_field.options = self._vm_options()
        self.vm_field.index = 0
        if select is not None:
            self.vm_field.load(select)

    def load_vm(self, name):
        """Load a saved VM's settings.  -> a message."""
        if name not in self.vms:
            return ''
        self.restore(self.vms[name])
        self.current_vm = name
        return 'opened saved VM %r' % name

    def save_vm(self, name):
        """Save the current settings as a named VM.  -> a message."""
        name = (name or '').strip()
        if not name:
            return 'no name given -- nothing saved'
        self.vms[name] = self.snapshot()
        self.current_vm = name
        self._refresh_vms(select=name)
        self.probe.save(self.snapshot(), self.vms)
        return 'saved VM %r -- it will be here next time' % name

    def delete_vm(self, name):
        """Forget a saved VM.  -> a message."""
        if not name or name not in self.vms:
            return 'no saved VM to delete -- select one with the arrows first'
        del self.vms[name]
        if self.current_vm == name:
            self.current_vm = None
        self._refresh_vms()
        self.probe.save(self.snapshot(), self.vms)
        return 'deleted VM %r' % name

    # ------------------------------------------------------------ result
    def argv(self):
        """The command line this menu describes."""
        g = lambda k: self.by_key[k]
        out = []
        kernel = g('kernel').value
        if not kernel:
            return None
        out += ['-k', kernel]
        root = g('root').value
        if root:
            path, kind = root
            if kind == 'initrd':
                out += ['-i', path]
                if self.persist:
                    out += ['-d', self.persist]
            else:
                out += ['-d', path]
        out += ['-m', str(g('mem').value)]
        out += ['--net', g('net').value]
        return out

    def problems(self):
        """Anything that would stop this configuration from booting."""
        bad = []
        if not self.by_key['kernel'].value:
            bad.append('no kernel found -- ./run.sh builds one, or: make get-kernel VER=6.6.162')
        if not self.by_key['root'].value:
            bad.append('no root filesystem chosen: the kernel will panic')
        return bad


#!/usr/bin/env python3
"""Download Alpine's static apk and its package-signing keys, for riscv64.

    python tools/get_apk.py              # -> ./apk.static, ./apk-keys/

mkrootfs.py bakes both into the root filesystems it builds, which is what lets
`apk add <package>` work in the guest.  Two separate pieces are needed:

  apk.static   the package manager itself, statically linked, so it runs in a
               root filesystem that has nothing else in it yet
  apk-keys/    the RSA public keys apk checks every index and package against.
               They are the reason the repositories can be plain http: what
               protects a download is its signature, not the transport.
"""

import argparse
import io
import os
import re
import sys
import tarfile
import urllib.request

MIRROR = 'https://dl-cdn.alpinelinux.org/alpine'
BRANCH = 'v3.20'
ARCH = 'riscv64'


def newest(repo, prefix):
    """The newest NAME-version.apk in an Alpine repository index page."""
    index = urllib.request.urlopen(repo, timeout=30).read().decode('utf-8', 'replace')
    names = re.findall(r'"(%s-[0-9][^"]*?\.apk)"' % re.escape(prefix), index)
    if not names:
        sys.exit('could not find %s in %s' % (prefix, repo))
    # version sort, so -r10 beats -r9 (a plain sort would not)
    return sorted(set(names), key=lambda n: [int(x) for x in re.findall(r'\d+', n)])[-1]


def members(data):
    """An .apk is concatenated gzip members: metadata, then the files."""
    return tarfile.open(fileobj=io.BytesIO(data), mode='r:gz')


def get(repo, prefix, what):
    name = newest(repo, prefix)
    sys.stderr.write('  fetching %s\n' % name)
    return urllib.request.urlopen(repo + name, timeout=120).read()


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-o', '--output', default='apk.static', help='where to write apk.static')
    p.add_argument('--keys', default='apk-keys', help='directory for the signing keys')
    p.add_argument('--mirror', default=MIRROR)
    p.add_argument('--branch', default=BRANCH)
    p.add_argument('--arch', default=ARCH)
    a = p.parse_args()
    repo = '%s/%s/main/%s/' % (a.mirror.rstrip('/'), a.branch, a.arch)

    with members(get(repo, 'apk-tools-static', 'apk')) as t:
        for m in t:
            if m.name.endswith('apk.static') and m.isfile():
                data = t.extractfile(m).read()
                break
        else:
            sys.exit('apk.static not found in apk-tools-static')
    with open(a.output, 'wb') as f:
        f.write(data)
    os.chmod(a.output, 0o755)
    print('wrote %s (%d KiB)' % (a.output, len(data) >> 10))

    # The keys live at etc/apk/keys/ in this package; older layouts used
    # usr/share/apk/keys/<arch>/.  Take every public key either way: they are
    # a few hundred bytes each, and apk needs whichever one signed the index.
    os.makedirs(a.keys, exist_ok=True)
    seen = set()                        # the same key appears under both layouts
    with members(get(repo, 'alpine-keys', 'keys')) as t:
        for m in t:
            if not m.isfile() or not m.name.endswith('.pub'):
                continue
            if '/apk/keys/' not in '/' + m.name:
                continue
            name = os.path.basename(m.name)
            with open(os.path.join(a.keys, name), 'wb') as f:
                f.write(t.extractfile(m).read())
            seen.add(name)
    if not seen:
        sys.exit('no signing keys found in alpine-keys')
    print('wrote %d signing keys to %s/' % (len(seen), a.keys))


if __name__ == '__main__':
    main()

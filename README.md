> this is just a vibe project. thank you claude.

# pyvm — a RISC-V virtual machine in Python that boots Linux

pyvm is a full-system emulator of a 64-bit RISC-V board closely modelled on
QEMU's `virt` machine, so a stock Linux kernel boots on it to a shell, in about
half a second. You start and resume machines from a small desktop window.

The guest's instructions run in a C engine (`pyvm/native/core.c`) that pyvm
compiles the first time it runs, so it needs a C compiler. The board around it
-- devices, firmware, networking, snapshots, the window -- is Python, using
nothing beyond the standard library.

## Architecture

| | |
|---|---|
| **ISA** | **RISC-V 64-bit, RV64GC** = RV64IMAFDC + Zicsr + Zifencei |
| Privilege | Machine / Supervisor / User modes (priv. spec 1.12) |
| MMU | **Sv39** paging, hardware A/D-bit updates, no ASIDs |
| FPU | single + double precision; exact IEEE-754 rounding, all 5 rounding modes, accrued flags |
| Harts | 1 |
| Firmware | built-in SBI v1.0 implemented in Python (TIME, IPI, RFENCE, HSM, SRST, DBCN, legacy console), **or** a real M-mode firmware such as OpenSBI via `--bios` |
| Timer | 10 MHz timebase; the guest's clock follows the host's, and idle (WFI) periods are slept (`--no-realtime`: 1 tick per instruction, idle skipped) |
| Network | virtio-net, with a NAT gateway (DHCP/DNS/ICMP/TCP/UDP, port forwarding) written in Python — or a host TAP device |

### Memory map / devices

| Address | Device | IRQ | Linux driver |
|---|---|---|---|
| `0x0010_0000` | SiFive test device (poweroff/reboot) | – | `syscon-poweroff` (bios mode) |
| `0x0010_1000` | Goldfish RTC (host wall clock) | 11 | `rtc-goldfish` |
| `0x0200_0000` | CLINT (mtime/mtimecmp/msip) | – | (used by M-mode firmware) |
| `0x0C00_0000` | PLIC (2 contexts: M, S) | – | `sifive-plic` |
| `0x1000_0000` | NS16550A UART | 10 | `8250` → **`ttyS0`** |
| `0x1000_1000` | virtio-mmio v2 block device (with `--disk`) | 1 | `virtio_blk` → **`/dev/vda`** |
| `0x1000_2000` | virtio-mmio v2 network device | 2 | `virtio_net` → **`eth0`** |
| `0x8000_0000` | RAM (default 128 MiB) | | |

The device tree is generated in Python at boot (no `dtc` needed). Linux sees:
`riscv,isa = "rv64imafdc_zicsr_zifencei"`, `mmu-type = "riscv,sv39"`.

## Quick start

```sh
./run.sh
```

That is all: it downloads and verifies Linux 6.1.74, builds the kernel, fetches
busybox, builds the root filesystems and opens [the window](#the-window), skipping
any step whose output already exists. Pick **Boot** and Linux runs in the terminal
you started from.

**The default root is Alpine Linux on an ext4 disk**, which is the combination
that makes the VM usable rather than just bootable:

- what you do in it is **still there next time** -- an initramfs root is RAM and
  is gone at poweroff;
- it comes with a **full userland** -- `curl`, CA certificates, a real `/etc` --
  rather than one busybox binary, so `apk add <package>` lands in a system that
  already works the way packages expect (`make apk PKG=...` can also install
  from the host in seconds instead of minutes --
  [see below](#install-from-the-host-not-inside-the-guest)).

It costs about 30 MiB downloaded once. Then the window opens; the other roots are
one choice away in it:

| Root filesystem | |
|---|---|
| `alpine.img` | Alpine on disk: files kept, `apk` works (the default) |
| `disk.img` | busybox on disk: files kept, `apk` works |
| `rootfs.cpio` | busybox in RAM, with `disk.img` mounted at `/persist`, which is where `apk` installs and files are kept |

Every one of them has `apk`: it is baked into each root filesystem pyvm builds
(see [Installing software](#installing-software-curl-apk-and-friends)), so
whichever you boot, `apk add <package>` works and what you install is still
there next time.

`./run.sh --rebuild` rebuilds the kernel and `--build-only` stops before the
window. A kernel fetched with `make get-kernel` is named after its version
(`Image-6.6.162`); the window lists every image it finds, and `./run.sh` does not
build another kernel from source when one is there.

The guest comes up with a working network ([below](#networking)): it asks pyvm's
built-in DHCP server for an address, so `ping`, `wget` and `nslookup` work in the
shell without any setup.

### Doing it by hand

Requires Python ≥ 3.8 with Tk (`python3-tk`), a C compiler (`gcc` or `clang`) and
a display; tested with CPython 3.13 on WSL. The commands below need no display.

```sh
# 1. userspace: static busybox for riscv64 (from Alpine) -> initramfs + ext4 disk
python3 tools/get_busybox.py                 # -> busybox.static
python3 tools/mkrootfs.py --busybox busybox.static --cpio rootfs.cpio --ext4 disk.img

# 2. kernel: build Linux 6.1.74 (the source is in ./linux-6.1.74) -> ./Image
tools/build_linux.sh linux-6.1.74

# 3. boot (networking is on by default: --net none turns it off)
python3 -m pyvm -k Image -i rootfs.cpio        # initramfs root
python3 -m pyvm -k Image -d disk.img           # or: ext4 root on /dev/vda
python3 -m pyvm -k Image -i rootfs.cpio --net user,hostfwd=tcp::8080-:80
```

The repository holds source only. The Linux tarball, `Image`, `busybox.static`,
`rootfs.cpio` and `disk.img` are downloaded or built on demand and are listed in
`.gitignore`, so a fresh clone needs one `./run.sh` first (a few minutes, mostly
the kernel build); after that it boots straight away.

Press **Ctrl-A then X** to quit the VM, or type `poweroff -f` in the guest.
**Ctrl-A then S** freezes the running machine to a snapshot and keeps going -- see
[Freezing a machine](#freezing-a-machine-snapshots). Ctrl-C goes to the guest
(the terminal is put into raw mode).

## Adding your Linux 6.1.74

pyvm boots the standard RISC-V **`arch/riscv/boot/Image`** (an ELF `vmlinux` works too).

**Let pyvm fetch one** (any released version -- see
[Choosing a Linux version](#choosing-a-linux-version-and-fetching-it)):

```sh
python3 tools/get_kernel.py --list      # what kernel.org is publishing
python3 tools/get_kernel.py 6.6.162     # download, verify, build -> ./Image-6.6.162
```

**From a source tree you already have:**

```sh
tools/build_linux.sh /path/to/linux-6.1.74            # small config, fastest boot
tools/build_linux.sh /path/to/linux-6.1.74 defconfig  # stock riscv defconfig
```

The script builds out of tree (`<src>/build-pyvm-<mode>/`) and copies the result
to `./Image`. It uses a `riscv64-linux-gnu-gcc` cross compiler if one is
installed, otherwise clang/LLVM (`LLVM=1`, or `LLVM=-18` style suffixes).

The default "tiny" mode is `make tinyconfig` plus the fragment
[`linux/pyvm.config`](linux/pyvm.config), which enables only what this machine
needs. If you configure the kernel yourself, make sure you have at least:

```
CONFIG_ARCH_RV64I=y  CONFIG_MMU=y  CONFIG_FPU=y  CONFIG_RISCV_ISA_C=y
CONFIG_SIFIVE_PLIC=y  CONFIG_RISCV_SBI_V01=y
CONFIG_SERIAL_8250=y  CONFIG_SERIAL_8250_CONSOLE=y  CONFIG_SERIAL_OF_PLATFORM=y
CONFIG_SERIAL_EARLYCON_RISCV_SBI=y  CONFIG_BLK_DEV_INITRD=y  CONFIG_BINFMT_ELF=y
CONFIG_DEVTMPFS=y  CONFIG_PROC_FS=y  CONFIG_SYSFS=y  CONFIG_TTY=y
CONFIG_VIRTIO_MMIO=y  CONFIG_VIRTIO_BLK=y  CONFIG_EXT4_FS=y     # for --disk
CONFIG_NET=y  CONFIG_INET=y  CONFIG_PACKET=y                    # for --net
CONFIG_NETDEVICES=y  CONFIG_VIRTIO_NET=y                        # (PACKET: udhcpc)
CONFIG_RANDOM_TRUST_BOOTLOADER=y                                # entropy, see below
```

**Entropy, and why TLS hangs without it.** This board has no hardware random
number generator — no `virtio-rng`, no CPU instruction (Zkr is not emulated).
Linux therefore has nothing to seed `/dev/random` from, its CRNG never finishes
initialising, and **every call to `getrandom()` blocks forever**. Programs that
avoid it (busybox `wget`, `nslookup`) work fine, which makes the failure
confusing: `curl --version` prints happily, while `curl https://...` hangs
without a single byte of output, because OpenSSL seeds its RNG at startup.

pyvm fixes this the way a real bootloader does: it puts 64 bytes from the host's
`os.urandom()` into the device tree as `/chosen/rng-seed`, which Linux mixes in
during `parse_dtb()`. The kernel only *credits* that seed as entropy when
`CONFIG_RANDOM_TRUST_BOOTLOADER=y`, so that option is required — it is in
[`linux/pyvm.config`](linux/pyvm.config).

Its Kconfig default is `y`, so a stock `defconfig` kernel already has it; only
`make tinyconfig` switches it off, which is why pyvm's fragment sets it back.

Note that the `random.trust_bootloader=1` **command-line parameter does not
help**, however plausible it looks. It is an `early_param`, and `setup_arch()`
calls `parse_dtb()` (which mixes the seed) before `parse_early_param()` (which
would parse the flag), so the seed has already been discarded as untrusted by
the time the parameter is read. The config option is the only way.

Keep `CONFIG_SMP` single-hart friendly (any `NR_CPUS` works; there is one
hart), and do **not** rely on Svpbmt/Zicbom/Sstc/V/H — they are not
emulated, and the kernel only uses them if the device tree advertises them.

**Kernel fix for clang builds.** Linux 6.1's riscv linker script does not
place the `.got` section. With clang/lld, the GOT (used for the kallsyms
tables) then lands in the init area that is freed after boot, and the first
stack trace afterwards dies with `kernel BUG at kernel/kallsyms.c:335`.
[`linux/patches/0001-riscv-place-got-in-data-section.patch`](linux/patches/0001-riscv-place-got-in-data-section.patch)
moves `.got` into the permanent data section; `build_linux.sh` applies it
automatically (it is a no-op for GCC builds). The copy of Linux 6.1.74 in this
directory already has it applied.

**Prebuilt Image:** just pass it with `-k`.

## The window

`./run.sh`, or `python3 -m pyvm` with no arguments, opens it -- styled, for the
fun of it, after Claude:

![the pyvm window](docs/gui.png)

On the left you pick a kernel, a root filesystem, memory and networking and press
**Boot**. pyvm reads the **Linux version and build date** out of every kernel
image and the **distribution** out of every disk image it finds, so you can tell
them apart. On the right is every machine you have
[*frozen*](#freezing-a-machine-snapshots); **Resume** thaws one.

Choosing something closes the window, and the Linux console then runs in the
terminal you launched from. The last choice is remembered in
`.pyvm-launcher.json`. The window only builds an ordinary
[command line](#command-line), so scripts can boot a machine without it.

### Naming a VM, and reopening it

Set a machine up the way you like it, press **Save as VM...** and give it a name.
It joins the **Saved VM** list, and choosing it there restores every setting.

A saved VM is a *configuration*, not a frozen machine -- it remembers what to
boot and how, not the contents of RAM. What it keeps between boots is therefore
whatever its root filesystem keeps: point one at a disk image (`disk.img`,
`alpine.img`, ...) and the files you created are still there when you reopen it;
point one at an initramfs and only the settings return (see
[Keeping your files](#keeping-your-files)). To keep two VMs truly independent,
give each its own disk -- `tools/mkrootfs.py --ext4 work.img` makes another one.

### Choosing a Linux version, and fetching it

`tools/get_kernel.py` asks kernel.org what it is publishing, then downloads,
verifies and builds the version you name. The new image is in the window the next
time it opens.

**The list is not a guess.** kernel.org publishes one `sha256sums.asc` per
series directory naming every tarball in it, so a version is listed exactly
when it can be both downloaded and verified -- about **1100 in v5.x, 770 in
v6.x and 50 in v7.x**. One download describes a whole series, and it is kept
in `.pyvm-kernels.json` for a day (`--no-cache` re-reads it); a published
checksum never changes, so a cached one is as good as a fresh one.

```sh
python3 tools/get_kernel.py --list              # what kernel.org offers now
python3 tools/get_kernel.py --list 6.6          # every 6.6 release, 163 of them
python3 tools/get_kernel.py --list 6            # every 6.x release, 767 of them
python3 tools/get_kernel.py 6.6.162             # -> ./Image-6.6.162
python3 tools/get_kernel.py 6.6.162 --fetch-only          # source only, no build
python3 tools/get_kernel.py --installed         # kernels already built here
make kernels                                    # the list
make get-kernel VER=6.6.162                     # fetch and build one
```

Each step is skipped when its result is already there, so an interrupted
download or a failed build costs nothing to retry:

| step | result |
|---|---|
| download | `linux-<version>.tar.xz`, resumable, 16 connections at once |
| verify | sha256 compared against kernel.org's signed `sha256sums.asc` |
| extract | `linux-<version>/` |
| build | `Image-<version>`, via `tools/build_linux.sh` and the same `linux/pyvm.config` |

The image is named after its version, and the window reads the `Linux version`
banner out of each one, so after fetching a few you can pick between them.

Two honest caveats:

- **What the checksum proves.** `sha256sums.asc` is PGP-signed by kernel.org,
  but comparing the sum against it only tells you the tarball matches what that
  file says, over the same TLS connection that served the tarball. Add
  `--verify-signature` for the real thing: it checks the PGP signature on the
  tarball with `gpg`, and tells you plainly when it cannot (no gpg, or their
  signing keys are not in your keyring).
- **Release candidates are refused.** kernel.org publishes no checksum list
  covering `-rc` tarballs or `linux-next`, and this script will not install
  something it cannot check. Released versions only.

A version pyvm has not been tried with may simply not build with the compiler
you have, or may need changes to `linux/pyvm.config`; the build output says
which, and nothing else is touched when it fails.

**6.6.162 was fetched and booted this way** to check the whole path works
(clang 18, the `linux/patches/` fix applied cleanly, all of
`tests/boot_linux.py` passed, networking included).

## Keeping your files

pyvm can boot three different roots, and they behave very differently:

| Root filesystem | | |
|---|---|---|
| `alpine.img` | a 512 MiB ext4 image | a real file on the host — **your changes are still there next boot** |
| `disk.img` | a 64 MiB ext4 image | the same, with busybox instead of a distribution |
| `rootfs.cpio` | an **initramfs**, with `disk.img` attached | `/` is RAM — **what you write there is gone at poweroff** — but `/persist` is the disk and is kept, and that is where `apk` installs |

**This is why the window starts on a disk.** The initramfs is the fastest to boot,
and a root in RAM is a clean slate every time, but a root that forgets everything
is a poor default.

The guest says which one it got, right under the welcome banner:

```
Storage: /dev/root - changes are saved
Storage: initramfs (RAM) - changes are LOST at poweroff; boot from a disk to keep them
```

(The second goes on to name `/persist` when a disk came along to be mounted there.)

(`/proc/mounts` calls a `root=`-mounted device `/dev/root`; it is `/dev/vda`,
the disk image.)

Anything you do then survives — new files, installed binaries, edited configs,
shell history:

```
root@pyvm:~# echo "my notes" > /root/notes.txt
root@pyvm:~# poweroff -f
    ... boot the same disk again ...
root@pyvm:~# cat /root/notes.txt
my notes
```

`poweroff -f`, `poweroff` and `exit` all flush the filesystem before stopping, so
they are safe. **Ctrl-A X is not** — it pulls the virtual power cord, and
whatever Linux still had in its page cache is lost. Use it only to escape a
wedged guest, and type `sync` first if you have just written something you care
about. `tests/persist.py` checks all three.

`tools/mkrootfs.py --ext4 disk.img --size 256` makes a bigger one. Note that `disk.img` is in `.gitignore`, so files you create inside
the guest stay on your machine and are not pushed to GitHub.

Once a machine boots the way you want, the window can
[name it and reopen it](#naming-a-vm-and-reopening-it) later -- the disk is what
makes "reopen" mean your files are still there.

To change a file *on* `disk.img` from the host, either boot the VM and edit it
in the guest, or rebuild the image with `tools/mkrootfs.py` (pass `--dir DIR` to
graft in files you want to keep). Do **not** patch a used image with `debugfs`:
once the guest has mounted it, ext4's journal can replay over edits made behind
its back, silently undoing them. `mkrootfs.py` only uses `debugfs` on an image
it has just created, whose journal is still empty.

## Freezing a machine (snapshots)

Keeping your *files* is one thing; keeping the whole **running machine** is
another. Press **Ctrl-A then S** and pyvm freezes everything on the spot -- all
of guest RAM, the CPU and its registers, every device, and a copy of the disk --
into `.pyvm-snapshots/<name>/`, then carries straight on. Later, thaw it:

```sh
python3 -m pyvm --resume <name>      # or click Resume in the window
```

and the guest picks up at the very next instruction. This is not a reboot and
not a saved configuration: a program caught mid-run, a file that only ever lived
in a RAM disk, a half-typed command -- all of it comes back, because the actual
contents of memory were written to disk and read back.

```
root@pyvm:~# ./long-running-thing &
root@pyvm:~# <Ctrl-A S>
[pyvm] frozen as "snap-20261124-2213" -- resume it from the pyvm window
    ... quit, reboot your laptop, come back tomorrow ...
$ python3 -m pyvm --resume snap-20261124-2213
root@pyvm:~# jobs          # still running
```

A snapshot is self-contained: it carries its own copy of the disk, so resuming
never disturbs the image you booted from. It is also immutable: every resume
starts again from the disk as it was frozen, so **anything you write after
resuming is lost unless you freeze again** (which makes a new snapshot). What a
snapshot cannot keep is the network -- the host sockets behind `--net user` are gone, so a resumed machine starts with a fresh
NAT and any open connections are broken, exactly as if the cable had been
unplugged and plugged back in. Everything inside the guest is untouched.

Snapshots compress well (RAM is mostly zeros), but a big machine still makes a
big file; delete the ones you are done with from the window, or just
`rm -r` their directories. `tests/test_snapshot.py` checks the save/restore is
byte-exact, and `tests/snapshot_boot.py` proves the point end to end -- it boots
Linux, writes a file that lives only in RAM, freezes, and finds it still there
after thawing in a brand-new process.

## Installing software: `curl`, `apk` and friends

Every root filesystem pyvm builds has Alpine's `apk` in it, so `apk add
<package>` works in all three ([how, below](#apk-on-the-busybox-roots)). The
busybox roots are still deliberately tiny otherwise -- one static binary, no
compiler, and `curl: not found` (busybox provides `wget` instead) -- so when you
want a userland that behaves the way packages expect, boot the **Alpine Linux**
image. It is the same kernel and the same VM, with a real distribution on it:

`./run.sh` builds `alpine.img` the first time, and the window starts on it.

`curl` and the CA certificates are already installed, and `apk` works against
Alpine's real repositories over the network pyvm provides:

```
pyvm:~# curl -sI https://www.alpinelinux.org/ | head -1
pyvm:~# apk update
pyvm:~# apk add jq git python3 build-base
```

`apk update` reports about 22,000 packages across `main` and `community`, all
built for riscv64. Because the image is an ext4 disk, anything you install
**stays installed** across reboots.

#### Interrupting `apk` causes a confusing error

Inside the guest `apk update` takes about 15 s and a small package a little less.
[Installing from the host](#install-from-the-host-not-inside-the-guest) is quicker
still. In the guest, pass `--no-progress`: the progress bar writes constantly to
the emulated serial console, one of the more expensive things this VM does.

The trap is that `apk` looks hung, so you interrupt it and try again, and the
first one has not finished letting go of its lock:

```
# apk add sl
ERROR: Unable to lock database: temporary error (try again later)
ERROR: Failed to open apk database: temporary error (try again later)
```

"temporary error (try again later)" is apk's own wording for `EAGAIN`, here from
`flock()` on `/lib/apk/db/lock`. Check with `ps | grep apk` and either wait for
it or `kill` it; the kernel drops the lock when the process exits, so there is
no stale lock to clean up. Deleting `/lib/apk/db/lock` is only worth trying if
`ps` shows nothing and it still fails.

Do not stop the VM in the middle of an `apk` transaction (especially not with
Ctrl-A X, which does not flush) — that can leave the package database
half-written.

#### HTTPS

TLS works; checking a certificate chain against the 217 KiB trust store is the
expensive part, and takes about a second:

```
curl https://dl-cdn.alpinelinux.org/     -> 200 in   1 s
curl https://example.com/                -> fails
```

The last line is not a pyvm bug — the handshake and the verification both work.
The problem is that some servers, Cloudflare among them, close an idle
connection after about ten seconds, which is less than the guest needs. A
capture shows the guest acknowledging the certificate, the server sending FIN
while the guest is still doing the maths, and curl then reporting
`Send failure: Broken pipe`. Against a more patient server the same request
succeeds. If you hit it, `-k` skips verification, `--cacert` with a trimmed
bundle cuts the parsing cost, and plain HTTP is unaffected.

### `apk` on the busybox roots

Alpine's package manager is not only in the Alpine image: `tools/get_apk.py`
fetches a statically linked `apk` and Alpine's signing keys, and `mkrootfs.py`
bakes them into every root filesystem it builds. Three pieces go in:

| in the image | what it is for |
|---|---|
| `/sbin/apk.static` | the package manager itself, static so it runs in a root with no libraries yet |
| `/etc/apk/keys/*.rsa.pub` | the 17 RSA keys every index and package is verified against |
| `/usr/bin/apk` | a wrapper that decides **where** to install, then calls `apk.static` |

The wrapper exists because where an install should go depends on how you booted,
and getting that wrong means losing it:

```sh
# root on a disk (alpine.img, disk.img): the root already persists, so apk
# installs into / the way it normally would.
# root in RAM (rootfs.cpio): apk installs into /persist instead.
```

`/persist` is the disk image that `/init` mounts when the root is an initramfs
and a disk was attached (the window attaches `disk.img` when you
pick `rootfs.cpio`). Two more things make a program installed
there actually runnable, both done by `/init`:

- **`/lib/ld-musl-riscv64.so.1` is symlinked into `/persist`.** A musl binary
  names its loader by absolute path, so without this an installed program
  cannot start at all -- the kernel has nothing to hand it to.
- **`PATH` gains `/persist/{usr/,}{s,}bin`, and `LD_LIBRARY_PATH` is set** to
  `/persist/lib:/persist/usr/lib`, so the program is found by name and finds its
  own shared libraries.

Because `apk` installs into the mounted disk and not into RAM, what you install
from the initramfs boot is still there after a poweroff -- and since `disk.img`
is a root you can also boot, it is a real root filesystem by then:
boot it directly and the packages are simply in `/usr/bin`.

#### The repositories are http, on purpose

`/etc/apk/repositories` points at `http://dl-cdn.alpinelinux.org`, not https.
That is not a shortcut around security: apk verifies every index and every
`.apk` against the keys above, so what makes a download trustworthy is its
signature, and the signature does not care how the bytes arrived. What https
would add here is only a slower connection. Alpine's own tooling has always verified packages this
way; see `/usr/bin/apk` in the guest, which says the same thing.

#### What it costs

`apk.static` is 3.0 MiB, which the initramfs has to carry and the kernel has to
unpack on every boot. Measured with `tests/boot_phases.py` (RV64GC, 128 MiB,
the same kernel, two runs each, to the shell prompt):

| | `rootfs.cpio` | instructions to a prompt |
|---|---|---|
| without apk | 1.0 MiB | 47.3 M |
| with apk | 4.1 MiB | 51.1 M (**+8%**) |

Nearly all of it is the unpacking itself: the `initrd unpacked` landmark moves
from 28.5 M to 36.9 M. A disk root pays none of this -- the image is read from
as it is used -- and `--no-apk` builds the small initramfs back if you want it.

Installing is not instant either, but it is usable: `apk add htop` (which pulls
in musl, `ncurses-terminfo-base` and `libncursesw` too) took **46 s** in the
guest with the C core, including fetching both package indexes.

#### What it costs

`apk.static` is 3.0 MiB, which the initramfs has to carry and the kernel has to
unpack on every boot. Measured with `tests/boot_phases.py` (RV64GC, 128 MiB,
the same kernel, two runs each, to the shell prompt):

| | `rootfs.cpio` | instructions to a prompt |
|---|---|---|
| without apk | 1.0 MiB | 47.3 M |
| with apk | 4.1 MiB | 51.1 M (**+8%**) |

Nearly all of it is the unpacking: the `initrd unpacked` landmark moves from
28.5 M to 36.9 M. A disk root pays none of it -- the image is read as it is
used -- and `mkrootfs.py --no-apk` builds the small initramfs back.

Installing is not instant either, but it is usable: `apk add htop`, which pulls
in musl, `ncurses-terminfo-base` and `libncursesw` as well, took **46 s** in the
guest with the C core, including fetching both package indexes.

#### What this does not give you

An install into `/persist` is reached through `PATH` and `LD_LIBRARY_PATH`, so
it is not quite the same as having the package in `/`:

- a program that looks for its own files under an absolute path such as
  `/usr/share/...` will not find them -- they are under `/persist/usr/share`;
- config a package drops in `/etc` lands in `/persist/etc`, where nothing else
  reads it;
- post-install scripts that expect to configure a system have nothing to
  configure.

For anything beyond "I want this tool at the prompt", boot a root that is a
disk (`disk.img` or `alpine.img`) and let apk install into `/` normally.

### Install from the host, not inside the guest

`apk` works in the guest, but it is quicker from outside. If a riscv64 user-mode emulator is installed
(`qemu-user-static`, which also registers riscv64 with binfmt), `mkalpine.py`
runs **the guest's own `apk`** on the host against the image's tree:

```sh
make apk PKG="htop ncdu"
# or: python3 tools/mkalpine.py --into alpine.img --pkg htop --pkg ncdu
```

The same two packages that need minutes inside the VM install in **under three
seconds**, and because it is really apk doing the work, apk's own database is
updated -- the guest knows the packages are installed and will not fetch them
again. Everything already in the image is kept: the image is read out, the
packages are added, and it is rebuilt and checked before replacing the original,
so an interrupted run cannot damage the disk you had.

Two things to know. Post-install scripts are skipped, because apk runs them
through `chroot()` and that needs privileges we do not have out here; run
`apk fix` in the guest if a package turns out to need its script. And without
`qemu-user-static` the tool falls back to unpacking `.apk` files itself, which
works but leaves apk's database unaware of them -- `--unpack` forces that path
if you want it.

### Baking packages into a fresh image

Installing inside the guest is slow — every instruction is emulated, so unpacking a
large package takes a while. `tools/mkalpine.py` can instead unpack packages on
the host at build time, so they are present on the very first boot and need no
network:

```sh
python3 tools/mkalpine.py --ext4 alpine.img --size 512 \
    --pkg curl --pkg jq --pkg python3
```

It reads Alpine's `APKINDEX`, resolves dependencies itself (`curl` alone pulls in
17 packages), verifies the root filesystem tarball against its published
sha256, and unpacks everything into the image. `--no-pkg` gives bare Alpine,
`--cpio` writes an initramfs instead of a disk, and `--dir DIR` grafts in files
of your own.

| | busybox (`disk.img`) | Alpine (`alpine.img`) |
|---|---|---|
| size | 64 MiB image, ~2 MiB used | 512 MiB image, ~30 MiB used |
| boot | fastest | a little slower |
| userland | one static busybox | musl, busybox, `apk` |
| packages | none | `apk add` anything in Alpine's riscv64 repos |

Both are ordinary pyvm disks, so everything else works
the same way. Neither image is in git (`.gitignore`); `run.sh` and
`tools/mkalpine.py` rebuild them.

### Claude Code, baked in

`mkalpine.py` can bake **Claude Code** into an image, so the machine boots with
`claude` already on its PATH:

```sh
make claude                 # builds claude.img, then:
python3 -m pyvm -k Image -d claude.img -m 2048 --net user
```
```
pyvm:~# export ANTHROPIC_API_KEY=sk-ant-...
pyvm:~# claude
```

**Expect to wait a little.** `claude --version` takes 33 s the first time and 10 s
after that, the interactive screen appears after about 65 s the first time, and
`claude -p` with a wrong key takes about 75 s to be turned away by the
API. A conversation with a real key has not been tested. [Freezing the
machine](#freezing-a-machine-snapshots) once `claude` is up saves repeating the
startup, though connections open at that moment are lost.

An image built earlier holds an older release. `make claude` would rebuild it and
lose what you keep in it; to upgrade it in place, run this in the guest:

```sh
cd /root && curl -fsSLO https://registry.npmjs.org/@anthropic-ai/claude-code/-/claude-code-2.1.112.tgz
tar xzf claude-code-2.1.112.tgz package/cli.js package/package.json
mv package/* /usr/lib/node_modules/@anthropic-ai/claude-code/
rm -r package claude-code-2.1.112.tgz
grep -q AUTOUPDATER /usr/bin/claude || sed -i '2i export DISABLE_AUTOUPDATER=1' /usr/bin/claude
```

What `--claude-code` does, and why:

- It builds from Alpine **edge**, where Node.js is packaged for riscv64, and adds
  `ripgrep` and `git`.
- It installs Claude Code **2.1.112** (April 2026), the last release published as
  a single JavaScript bundle. Later ones are native binaries with no riscv64
  build, so the launcher also turns the auto-updater off.
- The `claude` launcher uses Alpine's `rg` (the bundled one has no riscv64
  build), keeps Node's compile cache on disk, and preloads a small shim for
  `buffer.SlowBuffer`, which edge's Node has removed and this release needs.
- The kernel needs `CONFIG_ADVISE_SYSCALLS`, now set in `linux/pyvm.config`.
  Without `madvise()` V8 aborts with `Check failed: 0 == ret`, so **an `Image`
  built before this was added must be rebuilt**; `./run.sh` does so when it sees
  the config is newer.

## Networking

The guest gets a virtio-net NIC (`eth0`). Two backends drive it, chosen with
`--net`; **user networking is the default**, so `make run` already has a working
network.

### `--net user` — a NAT gateway written in Python

No privileges, no host configuration, nothing to set up: guest connections are
translated into ordinary host sockets, the way QEMU's `-netdev user` works.
pyvm implements the whole gateway itself — ARP, a DHCP server, an ICMP echo
responder, a DNS forwarder, IPv4 fragmentation and reassembly, UDP flows and a
TCP state machine with windowing and retransmission.

| Address | |
|---|---|
| `10.0.2.0/24` | the virtual network |
| `10.0.2.2` | gateway — and it *is* the host: `10.0.2.2:22` reaches the host's own SSH |
| `10.0.2.3` | DNS forwarder, onto the resolvers in the host's `/etc/resolv.conf` |
| `10.0.2.15` | the guest, handed out by the built-in DHCP server |

Both supplied root filesystems run `udhcpc` at boot, so the guest is already
configured by the time you get a prompt — it prints `Network: eth0 10.0.2.15`
on the way up. From the shell:

```sh
ifconfig eth0                       # inet addr:10.0.2.15  Mask:255.255.255.0
ip route                            # default via 10.0.2.2 dev eth0
ping -c 2 10.0.2.2                  # the gateway answers echo requests
nslookup example.com                # through the forwarder on 10.0.2.3
wget -q -O - http://example.com/    # ordinary outbound TCP
```

Options go after `user`, comma-separated:

```sh
python3 -m pyvm -k Image -i rootfs.cpio --net user,hostfwd=tcp::8080-:80
```

Something in the guest has to be listening on the forwarded port — the busybox
root filesystem here has no SSH or web server, but `nc` is enough to try it out.
Boot with `--net user,hostfwd=tcp::8080-:5000`, then:

```
# nc -l -p 5000 -e /bin/echo hello-from-the-guest     # in the guest
$ nc 127.0.0.1 8080                                   # on the host
hello-from-the-guest
```

| Option | |
|---|---|
| `hostfwd=tcp::8080-:80` | forward a host port into the guest — repeatable, `tcp` or `udp`. Full form `tcp:hostaddr:hostport-:guestport`; the host address defaults to `127.0.0.1`, so pass `0.0.0.0` to expose the guest to your LAN |
| `net=10.0.2.0/24` | the virtual network |
| `host=`, `dns=`, `guest=` | override the gateway, DNS and guest addresses |
| `dnsserver=1.1.1.1` | forward DNS here instead of the host's resolvers |
| `restrict=on` | isolate the guest: only DHCP and DNS work, nothing reaches the host or the internet |
| `mac=`, `mtu=`, `debug=on` | NIC address, MTU, and tracebacks for dropped packets |

#### `ping` to the outside needs one host setting

TCP, UDP and DNS reach the internet with no setup at all. **ICMP is the
exception**, because Linux lets only privileged processes send it: pyvm needs
either a ping socket (allowed per group by a sysctl) or `CAP_NET_RAW`. Most
distributions enable the first; WSL2 and some containers ship it disabled, which
looks like this:

```
root@pyvm:~# ping google.com
PING google.com (74.125.204.139): 56 data bytes
pyvm: net: ping to the outside needs an ICMP socket, which this user may not open
5 packets transmitted, 0 packets received, 100% packet loss
```

Note that the name *did* resolve — only the echo request was dropped. Allow it
on the host, once:

```sh
sudo sysctl -w net.ipv4.ping_group_range="0 $(id -g)"
```

pyvm re-checks every few seconds, so a running VM starts pinging without a
restart. To make it survive a reboot, either `/etc/sysctl.d/10-ping.conf`:

```
net.ipv4.ping_group_range = 0 1000
```

or, on WSL2 (where sysctls reset with the VM), `/etc/wsl.conf`:

```ini
[boot]
command = "sysctl -w net.ipv4.ping_group_range='0 1000'"
```

Pings to the gateway (`10.0.2.2`) are answered by pyvm itself and always work,
so they are a good way to check the NIC without needing any of this.

**Other limits** — the same as every slirp-style stack: ICMP errors are not
relayed, raw IP protocols other than TCP/UDP/ICMP-echo do not pass, and the
guest is not reachable except through `hostfwd`. For those, use TAP.

> Busybox here provides **`wget`**, not `curl` — `curl: not found` is expected.

### `--net tap` — a real interface

The guest becomes a genuine host on a host network link. This needs a TAP device
you are allowed to open:

```sh
sudo ip tuntap add dev pyvm0 mode tap user $USER
sudo ip addr add 10.0.3.1/24 dev pyvm0
sudo ip link set pyvm0 up
python3 -m pyvm -k Image -i rootfs.cpio --net tap,ifname=pyvm0
```

Then give the guest an address on that link (`ip addr add 10.0.3.15/24 dev eth0;
ip route add default via 10.0.3.1`), and set up NAT on the host if it should
reach further (`iptables -t nat -A POSTROUTING -s 10.0.3.0/24 -j MASQUERADE`).
`--net tap,fd=N` uses a descriptor you opened yourself.

## Command line

The window covers everyday use. Scripts and the tests use the same options it
produces:

```
python3 -m pyvm                 open the window
python3 -m pyvm [options]
  -k, --kernel IMAGE    Linux Image (or vmlinux ELF)
  -i, --initrd FILE     initramfs (cpio, optionally gzip'd)
  -d, --disk FILE       raw disk image -> /dev/vda
  -n, --net SPEC        network backend: user[,OPT=VAL...] (default), tap or none
  -a, --append ARGS     kernel command line
                        default: "console=ttyS0 earlycon=sbi" (+ "root=/dev/vda rw" with --disk)
  -m, --mem MiB         RAM size (default 128)
  --resume NAME         thaw a frozen machine
  --bios FILE           boot M-mode firmware (e.g. OpenSBI fw_jump.bin) instead of the
                        built-in Python SBI; the kernel is loaded at 0x80200000
  --bare ELF            run a bare-metal program in M-mode (riscv-tests, HTIF tohost)
  --no-realtime         deterministic time: skip idle periods instead of sleeping
  --max-insns N         stop after N instructions
  --stats               print instruction count and speed at exit
```

## Performance

Measured on a 12-core x86-64 WSL2 host with CPython 3.13, 128 MiB guest:

| Workload | time |
|---|---|
| boot to shell prompt (busybox initramfs) | 0.6 s |
| boot to shell prompt (Alpine) | 0.7 s |
| `seq 1 20000 \| awk '{s+=$1} END {print s}'` | 1.9 s |
| `md5sum` of 2 MiB | 0.2 s |
| `gzip -c` of 1 MiB | 0.4 s |
| shell loop, 3000 iterations | 0.6 s |
| `ls -lR /` | 2.6 s |
| Alpine: `apk update` | 15 s |
| Alpine: `curl -I https://dl-cdn.alpinelinux.org/` | 1.1 s |

Reproduce with `python3 tests/bench_guest.py --kernel Image --initrd rootfs.cpio`.

### The engine

`pyvm/native/core.c` is an RV64 interpreter in C. It covers:
- RV64IMAC, F and D, and the Zicsr accesses the kernel makes all the time:
  `sstatus`, the S-mode trap CSRs, `fcsr`, and the counters;
- an Sv39 page walker with hardware A/D updates, a 4096-entry TLB and PMP;
- S-mode exceptions (syscalls, page faults) and `sret`;
- a cache of decoded instructions.

Everything else is handed to Python one instruction at a time: M-mode traps and
the SBI, MMIO devices, `wfi`, `sfence.vma`, page-crossing misaligned accesses,
`RMM` rounding. Registers live in `ctypes` arrays that both sides use directly,
so switching sides costs about a microsecond.

Floating point runs on the host FPU with the guest's rounding mode, and the
host's exception flags become `fflags`. The RISC-V rules the host does not
follow are done by hand: canonical NaNs, saturating conversions, min/max,
NaN-boxing and compare flags.

The Python side implements every instruction, not only the ones it is handed, so
it can serve as a reference: `tests/test_core.py` runs random programs, and random
page tables and PMP settings, on both and requires identical results.

The engine is compiled once into `~/.cache/pyvm/core-<hash>.so` with `cc` (`$CC`
if set), so the first run takes about a second longer.

How fast is that next to a "real" VM? KVM cannot help: the guest is RISC-V and
the host x86. QEMU translates guest code to host machine code and is several times
faster; closing that gap would take a binary translator.

Networking is driven from the same loop as everything else: the backend's host
sockets live on their own thread, the device is polled once per instruction
batch, and an arriving packet wakes the hart out of `WFI` instead of waiting for
the next timer tick, so round trips to the host cost about a millisecond.

### Where a boot's instructions go

`tests/boot_phases.py` reports the instruction count as the guest passes
landmarks in its own console output.  Instruction counts repeat to about
0.02% between runs, so they are the honest way to compare two images; wall
time on a loaded host is not.

```sh
python3 tests/boot_phases.py --kernel Image --initrd rootfs.cpio --repeat 2
python3 tests/boot_phases.py --kernel Image --disk disk.img
```

Most of a boot is the kernel: of the ~47 M instructions to the prompt with the
busybox initramfs, ~34 M happen before `/init` runs, and ~26 M of those are
unpacking the 1 MB initramfs into a ramfs.  Userspace is the remaining ~7 M.

One thing in there was worth fixing.  busybox is a single binary that decides
what to be from `argv[0]`, so it needs ~300 symlinks (`/bin/ls`,
`/usr/bin/awk`, …) pointing at it, and the init script used to make them at
every boot with `busybox --install -s`.  `tools/mkrootfs.py` now bakes them
into the image at build time instead, reading busybox's own applet table out
of the binary (see `busybox_applets()`), so the guest does not have to:

| root filesystem | before | after | |
|---|---|---|---|
| ext4 disk, first boot | 73.4 M | **43.0 M** | −41% |
| initramfs, every boot | 48.6 M | **46.5 M** | −4.3% |

The disk gains far more because each symlink there is a journalled ext4
metadata write through the emulated virtio-blk device — 30.6 M instructions
for the 303 links, against 6.3 M for the same links in a ramfs.  An initramfs
gives most of its saving back, because the kernel then has 303 more cpio
entries to unpack (4.2 M), but what is left applies to every boot, while a
disk only ever paid on its first one.

Two other shapes were measured and rejected: cpio **hardlinks** instead of
symlinks are worse than changing nothing (50.9 M — the kernel links *and*
opens each entry), and making **no links at all** does not work, because this
busybox is built without a standalone shell, so without links even `mount` is
not found and `/init` dies.

The links are still identical to what the guest used to make: the names and
directories read out of the binary match, one for one, the 305 links a real
`busybox --install -s` left behind.  The init script keeps its
`[ -e /bin/ls ] || busybox --install -s` guard, so an image built with
`--no-applets`, or from a busybox whose table `mkrootfs` cannot read, still
works the old way.

## Testing

```sh
# ISA compliance: riscv-tests (rv64ui/um/ua/uf/ud/uc/si/mi, physical + virtual-memory envs)
python3 tests/run_isa_tests.py /path/to/riscv-tests/isa-binaries    # 244/244 pass

# full system: boot Linux, run shell commands, power off
python3 tests/boot_linux.py --kernel Image --initrd rootfs.cpio
python3 tests/boot_linux.py --kernel Image --initrd rootfs.cpio --disk disk.img

# networking, inside the guest: DHCP, ping, a TCP download from a server on the
# host, and an inbound connection through a forwarded port
python3 tests/boot_linux.py --kernel Image --initrd rootfs.cpio --net
python3 tests/boot_linux.py --kernel Image --initrd rootfs.cpio --net --net-external

# the network stack on its own, against a fake guest: no kernel, runs in a second
python3 tests/test_net.py -v        # 10/10 pass, incl. 256 KiB TCP both ways

# persistence: write a file, stop the VM three different ways, boot again and
# look for it (says which ways of exiting are safe)
python3 tests/persist.py --kernel Image --disk disk.img

# what the window offers and the command line it builds
python3 tests/test_launcher.py

# the desktop window (skips itself where there is no display)
python3 tests/test_gui.py

# a hostile guest: malformed virtqueues, PMP, resource exhaustion
python3 tests/test_memsafe.py
python3 tests/test_security.py

# snapshots: byte-exact save/restore of RAM, registers and devices...
python3 tests/test_snapshot.py
# ...and the real thing: boot, write a RAM-only file, freeze, resume, find it
python3 tests/snapshot_boot.py --kernel Image --initrd rootfs.cpio

# busybox's applet table: that mkrootfs can still read it out of the binary,
# that it refuses to guess, and that the links land in the image
python3 tests/test_applets.py

# apk in the guest: that it, its keys and the repository list are baked in, and
# that the wrapper installs into / on a disk root but into the mounted /persist
# on an initramfs root -- getting that wrong loses the install at poweroff
python3 tests/test_apk.py           # 13/13 pass, offline

# where a boot spends its instructions (use this to check an optimisation)
python3 tests/boot_phases.py --kernel Image --initrd rootfs.cpio --repeat 2

# the C engine against the Python reference: random programs, then random page
# tables, PMP entries and privilege modes -- no toolchain or kernel needed
python3 tests/test_core.py
```

## Source layout

```
pyvm/
  cpu.py         hart state, CSRs, traps/interrupts, MMU, PMP; drives the engine
  decode.py      RV64GC decoder -> per-instruction closures (incl. compressed)
  native/        core.c, the engine: RV64 interpreter, MMU, PMP, FPU; and the
                 ctypes loader that compiles it on first use
  fpu.py         exact IEEE-754 binary32/binary64 arithmetic for F/D
  sbi.py         built-in SBI firmware
  machine.py     board: RAM, bus, device tree, image loading, main loop, idle
  fdt.py         device tree blob writer
  console.py     host terminal <-> UART (raw mode, Ctrl-A X quit, Ctrl-A S freeze)
  snapshot.py    freeze/thaw a running machine: RAM + registers + devices + disk
  devices/       uart.py plic.py clint.py rtc.py testdev.py
                 virtio.py      shared virtio-mmio v2 transport (registers, virtqueues)
                 virtio_blk.py  block device  -> /dev/vda
                 virtio_net.py  network device -> eth0
  gui.py         the window (Tk)
  launcher.py    what the window offers: finds images, reads their versions, builds argv
  net/           slirp.py  user-mode NAT gateway: ARP, DHCP, DNS, ICMP, UDP, TCP
                 tap.py    host TAP device
                 frame.py  Ethernet/ARP/IPv4/ICMP/UDP/TCP headers and checksums
linux-6.1.74/     Linux source (patched); built out of tree in build-pyvm-<mode>/
linux/pyvm.config kernel config fragment
linux/patches/    kernel fixes applied by build_linux.sh
tools/
  build_linux.sh  build a kernel Image for pyvm   (run.sh drives all of tools/)
  get_busybox.py  download a static riscv64 busybox
  mkrootfs.py     make an initramfs (pure Python cpio) and/or ext4 disk image
  mkalpine.py     build an Alpine riscv64 root filesystem with apk and curl,
                  resolving .apk dependencies from APKINDEX itself
tests/            riscv-tests runner, Linux boot test, network stack test,
                  disk persistence test, window tests, snapshot tests, hostile
                  guest tests, engine-versus-reference test
```

## Memory isolation

- **Guest from host.** Guest RAM is one `mmap`. Every guest address is translated
  to an offset into it and range-checked before use; anything else goes to a
  device's register handler or faults. There are no host pointers for a guest to
  forge. The engine is C, so here a mistake would matter: every access goes
  through one translation routine that only yields offsets inside guest RAM, and
  none crosses a page.
- **Processes from each other and from the kernel.** The Sv39 page tables,
  including the U, R/W/X and SUM/MXR rules, are checked when a translation is
  first used. The TLB keeps the page's permissions and they are checked against
  the current privilege on every access; it is flushed on `satp` writes and `sfence.vma`.
- **Kernel from firmware.** With the built-in SBI the firmware is Python code
  outside guest memory. With `--bios`, PMP protects it.
- **Devices.** Virtqueues are guest-written, so each descriptor is checked to lie
  in guest RAM, chains cannot loop, and disk requests cannot pass the end of the
  image. A driver that breaks the rules gets `DEVICE_NEEDS_RESET`.
- **Host resources.** TLBs, decoded instructions, network buffers and sockets all have
  ceilings, so a guest cannot exhaust the host through them.

What this does not cover: pyvm runs as an ordinary process with your
permissions, with no OS sandbox around it, so a bug in the C engine would not be
contained by anything else. With `--net user` the guest can reach
services on the host's loopback through 10.0.2.2, unless `restrict=on`; choose
Network `none` for a guest you do not trust. Only resume snapshots you trust. `tests/test_memsafe.py` and
`tests/test_security.py` play the hostile guest.

## Limitations

- one hart; no SMP
- PMP is enforced at 4 KiB granularity; no ASIDs; Sv39 only (Linux falls back
  from Sv57/Sv48 automatically)
- no vector (V), hypervisor (H), Svpbmt, Sstc or Zicbom extensions
- virtio-net offers no checksum or segmentation offload, so throughput is bounded
  by Python; user networking carries TCP, UDP and ICMP echo, not arbitrary IP
  protocols (use `--net tap` for those)
- IPv6 is not routed by the user-mode gateway

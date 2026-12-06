# Convenience targets for pyvm.  Everything here is optional; the VM itself is
# just `python -m pyvm`.
#
#   make busybox                      download a static riscv64 busybox
#   make apk-static                   download Alpine's static apk + its keys
#   make rootfs                       build rootfs.cpio (initramfs) and disk.img (ext4)
#   make kernel LINUX=../linux-6.1.74 build Image from your Linux source tree
#                                     (KERNEL_OUT=Image-mine names it otherwise)
#   make kernels                      list the Linux versions kernel.org offers
#   make get-kernel VER=6.6.162       download that version -> Image-6.6.162
#   make run                          boot Alpine: files kept, apk works (default)
#   make run-initrd                   boot the initramfs + disk.img as /persist
#   make run-disk                     boot busybox on disk.img: files kept, no apk
#   make alpine                       build alpine.img (Alpine Linux: apk, curl)
#   make apk PKG="htop jq"            install packages into alpine.img from the HOST
#                                     (seconds, instead of minutes inside the VM)
#   make run NET='user,hostfwd=tcp::8080-:80'   boot with a host port forwarded in
#   make test                         boot, run shell checks, power off (headless)
#   make test-net                     the same, plus the network checks
#   make test-slirp                   test the network stack alone (no kernel needed)
#   make test-persist                 check the disk keeps files across a reboot
#   make test-applets                 check busybox's applet table can be read
#   make test-apk                     check the guest's apk installs where it lasts
#   make test-jit                     compiled code agrees with the interpreter (no kernel needed)
#   make boot-phases                  where a boot spends its instructions

PYTHON  ?= python3
LINUX   ?= linux-6.1.74
CONFIG  ?= tiny
MEM     ?= 128
# Prefer ./Image, else the newest Image-<version> that tools/get_kernel.py or
# the boot menu left here, so `make run` does not ignore a kernel you fetched.
IMAGE   ?= $(firstword $(shell ls -t Image Image-* 2>/dev/null) Image)
# Where `make kernel` writes.  Kept separate from IMAGE, which resolves to a
# kernel that already exists -- building would otherwise overwrite it.
KERNEL_OUT ?= Image
NET     ?= user

# Alpine wants more room than the busybox initramfs, but `make run MEM=512`
# must still win, so only the built-in default is raised.
ALPINE_MEM = $(if $(filter command line,$(origin MEM)),$(MEM),256)

.PHONY: busybox apk-static rootfs kernel kernels get-kernel alpine apk \
	run run-initrd run-disk run-alpine \
	test test-net test-slirp test-persist test-launcher test-applets test-apk test-jit \
	test-security boot-phases

busybox: busybox.static
busybox.static:
	$(PYTHON) tools/get_busybox.py -o $@

# Alpine's package manager and the keys it checks downloads against; mkrootfs
# bakes them into every root filesystem, so `apk add` works in the guest.
apk-static: apk.static
apk.static:
	$(PYTHON) tools/get_apk.py -o $@ --keys apk-keys

rootfs: rootfs.cpio disk.img
rootfs.cpio: busybox.static apk.static tools/mkrootfs.py
	$(PYTHON) tools/mkrootfs.py --busybox busybox.static --cpio rootfs.cpio

# disk.img holds whatever the guest wrote, so it is built once and then left
# alone -- delete it yourself to start over.  (run.sh has always done this;
# the rule above used to build both, which meant touching tools/mkrootfs.py
# was enough to make `make run` overwrite the disk and lose the guest's files.)
disk.img: | busybox.static apk.static
	$(PYTHON) tools/mkrootfs.py --busybox busybox.static --ext4 $@ --size 64

kernel:
	tools/build_linux.sh $(LINUX) $(CONFIG) $(abspath $(KERNEL_OUT))

# Only reached when there is no kernel image at all; make's own message for a
# missing prerequisite does not say what to do about it.
Image:
	@echo 'No kernel image here.  Either fetch one:'                    >&2
	@echo '    make get-kernel VER=6.6.162      (see: make kernels)'    >&2
	@echo 'or build one from a source tree:'                            >&2
	@echo '    make kernel LINUX=/path/to/linux-6.1.74'                 >&2
	@exit 1

# Fetch a kernel version from kernel.org and build it (also on `g` in the menu).
kernels:
	$(PYTHON) tools/get_kernel.py --list

get-kernel:
	@test -n "$(VER)" || { echo 'usage: make get-kernel VER=6.6.162'; exit 1; }
	$(PYTHON) tools/get_kernel.py $(VER)

alpine: alpine.img
alpine.img: tools/mkalpine.py tools/mkrootfs.py
	$(PYTHON) tools/mkalpine.py --ext4 $@ --size 512

# Installing inside the guest takes minutes; doing it out here takes seconds.
apk: alpine.img
	@test -n "$(PKG)" || { echo 'usage: make apk PKG="htop jq"'; exit 1; }
	$(PYTHON) tools/mkalpine.py --into alpine.img $(patsubst %,--pkg %,$(PKG))

# The default root is Alpine on a disk: an initramfs forgets everything at
# poweroff and busybox has no package manager.  run-initrd is the old default.
run run-alpine: $(IMAGE) alpine.img
	$(PYTHON) -m pyvm -k $(IMAGE) -d alpine.img -m $(ALPINE_MEM) --net $(NET)

# The initramfs root is RAM; disk.img rides along as /persist so that apk
# installs, and anything else written there, outlast the poweroff.
run-initrd: $(IMAGE) rootfs.cpio disk.img
	$(PYTHON) -m pyvm -k $(IMAGE) -i rootfs.cpio -d disk.img -m $(MEM) --net $(NET)

run-disk: $(IMAGE) disk.img
	$(PYTHON) -m pyvm -k $(IMAGE) -d disk.img -m $(MEM) --net $(NET)

test: $(IMAGE) rootfs.cpio
	$(PYTHON) tests/boot_linux.py --kernel $(IMAGE) --initrd rootfs.cpio --mem $(MEM)

test-net: $(IMAGE) rootfs.cpio
	$(PYTHON) tests/boot_linux.py --kernel $(IMAGE) --initrd rootfs.cpio --mem $(MEM) --net

test-slirp:
	$(PYTHON) tests/test_net.py

test-persist: $(IMAGE) disk.img
	$(PYTHON) tests/persist.py --kernel $(IMAGE) --disk disk.img --mem $(MEM)

test-launcher:
	$(PYTHON) tests/test_launcher.py

test-applets:
	$(PYTHON) tests/test_applets.py

test-apk:
	$(PYTHON) tests/test_apk.py

test-jit:
	$(PYTHON) tests/test_jit.py

test-security:
	$(PYTHON) tests/test_security.py

boot-phases: $(IMAGE) rootfs.cpio
	$(PYTHON) tests/boot_phases.py --kernel $(IMAGE) --initrd rootfs.cpio \
		--mem $(MEM) --repeat 2

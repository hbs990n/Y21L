#!/usr/bin/env python3
"""Pack an Android boot image (header v0, arm64 msm8916 layout) for lk2nd.

Usage:
  mkmainlineboot.py --kernel Image.gz --ramdisk initramfs.cpio.gz \
                    [--dtb msm8916-vivo-y21l.dtb] [--append-dtb] --out boot.img
"""
import argparse, struct, os, hashlib

PAGE = 2048
BASE = 0x80000000
KERNEL_OFF = 0x00200000          # arm64 Image 要求 2MB 对齐（0x80080000 不是）
RAMDISK_OFF = 0x04000000         # 0x84000000，避免和 30MB 级 Image 重叠
TAGS_OFF = 0x00000100


def align(x, p=PAGE):
    return (x + p - 1) // p * p


def build(kernel, ramdisk, cmdline, dtb=None, append_dtb=False):
    k = kernel
    if append_dtb and dtb:
        k = kernel + dtb
    # kernel 与 ramdisk 不能重叠：ramdisk 至少放在 kernel 末尾再隔 1MB，且 2MB 对齐
    kaddr = BASE + KERNEL_OFF
    raddr = BASE + RAMDISK_OFF
    need = ((kaddr + len(k) + 0x100000 + 0x1FFFFF) // 0x200000) * 0x200000
    if need > raddr:
        raddr = need
    hdr = bytearray(PAGE)
    hdr[0:8] = b'ANDROID!'
    struct.pack_into('<I', hdr, 0x08, len(k))
    struct.pack_into('<I', hdr, 0x0C, kaddr)
    struct.pack_into('<I', hdr, 0x10, len(ramdisk))
    struct.pack_into('<I', hdr, 0x14, raddr)
    struct.pack_into('<I', hdr, 0x18, 0)
    struct.pack_into('<I', hdr, 0x1C, 0)
    struct.pack_into('<I', hdr, 0x20, BASE + TAGS_OFF)
    struct.pack_into('<I', hdr, 0x24, PAGE)
    struct.pack_into('<I', hdr, 0x28, 0)          # header_version = 0
    struct.pack_into('<I', hdr, 0x2C, 0)          # os_version
    hdr[0x30:0x40] = b'Y21L-mainline'.ljust(16, b'\0')
    c = cmdline.encode()[:511]
    hdr[0x40:0x40 + len(c)] = c
    # id: sha1 of kernel+size+ramdisk+size (informational only)
    h = hashlib.sha1()
    h.update(k); h.update(struct.pack('<I', len(k)))
    h.update(ramdisk); h.update(struct.pack('<I', len(ramdisk)))
    hdr[0x240:0x248] = h.digest()[:8]

    out = bytes(hdr)
    out += k + b'\0' * (align(len(k)) - len(k))
    out += ramdisk + b'\0' * (align(len(ramdisk)) - len(ramdisk))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--kernel', required=True)
    ap.add_argument('--ramdisk', required=True)
    ap.add_argument('--dtb')
    ap.add_argument('--append-dtb', action='store_true')
    ap.add_argument('--cmdline', default='console=tty0 console=ttyMSM0,115200n8 loglevel=7 rw rootwait')
    ap.add_argument('--out', required=True)
    a = ap.parse_args()

    kernel = open(a.kernel, 'rb').read()
    ramdisk = open(a.ramdisk, 'rb').read()
    dtb = open(a.dtb, 'rb').read() if a.dtb else None
    img = build(kernel, ramdisk, a.cmdline, dtb, a.append_dtb)
    open(a.out, 'wb').write(img)
    print('%-28s %8d bytes  kernel=%d ramdisk=%d dtb_append=%s md5=%s'
          % (os.path.basename(a.out), len(img), len(kernel), len(ramdisk),
             bool(a.append_dtb), hashlib.md5(img).hexdigest()))


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Prepare msm8916-mainline linux tree for a 32-bit ARM (ARMv7) build
with the vivo Y21L / pd1419 device tree.

Usage: python3 mainline32_patch.py <linux-tree>

Upstream already supports 32-bit msm8916 by concatenating the arm64 defconfig
with arch/arm/configs/msm8916_defconfig.part, and by having tiny arm32 DTS
wrappers that include the shared arm64 DTS plus qcom-msm8916-smp.dtsi.
We follow exactly that pattern for the vivo Y21L board.
"""
import os
import sys


def fail(msg):
    print("[patch32] ERROR: " + msg)
    sys.exit(1)


def patch(root):
    # 1) 32-bit defconfig = upstream arm64 defconfig + arm-specific part
    a64 = os.path.join(root, "arch/arm64/configs/msm8916_defconfig")
    part = os.path.join(root, "arch/arm/configs/msm8916_defconfig.part")
    a32 = os.path.join(root, "arch/arm/configs/msm8916_defconfig")
    if not os.path.exists(a64) or not os.path.exists(part):
        fail("missing arch/arm64/configs/msm8916_defconfig or "
             "arch/arm/configs/msm8916_defconfig.part")
    cfg = open(a64).read().rstrip() + "\n\n" + open(part).read()
    with open(a32, "w") as f:
        f.write(cfg)
    print("[patch32] defconfig built: %d bytes" % len(cfg))

    # 2) 32-bit DTS wrapper. Same pattern as qcom-msm8916-samsung-e5.dts.
    dts_dir = os.path.join(root, "arch/arm/boot/dts/qcom")
    if not os.path.isdir(dts_dir):
        fail("missing " + dts_dir)
    dts = os.path.join(dts_dir, "qcom-msm8916-vivo-y21l.dts")
    body = ("// SPDX-License-Identifier: GPL-2.0-only\n"
            '#include "arm64/qcom/msm8916-vivo-y21l.dts"\n'
            '#include "qcom-msm8916-smp.dtsi"\n'
            "\n"
            "/* Reserve a tiny DDR window for the WB32 black-box probes.\n"
            " * 0x9f000000 is normally usable RAM, so without this the kernel\n"
            " * allocates/reuses the page and corrupts (or is corrupted by)\n"
            " * the probe words.  Keep the linear map (no no-map) so the\n"
            " * kernel-side __va() writes still work.\n"
            " */\n"
            "/ {\n"
            "\treserved-memory {\n"
            "\t\twb32_diag: wb32-diag@9f000000 {\n"
            "\t\t\treg = <0x0 0x9f000000 0x0 0x1000>;\n"
            "\t\t};\n"
            "\t};\n"
            "};\n")
    with open(dts, "w") as f:
        f.write(body)
    print("[patch32] DTS written: " + dts)

    # 3) Makefile entry (idempotent)
    mk = os.path.join(dts_dir, "Makefile")
    s = open(mk).read()
    if "qcom-msm8916-vivo-y21l.dtb" not in s:
        anchor = "\tqcom-msm8916-samsung-e5.dtb \\\n"
        if anchor not in s:
            fail("Makefile anchor not found")
        s = s.replace(anchor,
                      "\tqcom-msm8916-vivo-y21l.dtb \\\n" + anchor, 1)
        with open(mk, "w") as f:
            f.write(s)
        print("[patch32] Makefile updated")
    else:
        print("[patch32] Makefile entry already present")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        fail("usage: mainline32_patch.py <linux-tree>")
    patch(sys.argv[1])

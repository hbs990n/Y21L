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
            "/* Reserve the DDR window the bootloader uses as its display\n"
            " * framebuffer.  Stock LK draws the boot logo into 0x83200000\n"
            " * (480x854 RGB888) and leaves the MDP pipeline running; keeping\n"
            " * the window out of the page allocator lets msm8916_splashfb\n"
            " * map it and redraw it, and stops the kernel from handing those\n"
            " * pages to somebody else.\n"
            " */\n"
            "/ {\n"
            "\treserved-memory {\n"
            "\t\twb32_diag: wb32-diag@9f000000 {\n"
            "\t\t\treg = <0x0 0x9f000000 0x0 0x40000>;\n"
            "\t\t};\n"
            "\t\tsplash_fb: splash-fb@83200000 {\n"
            "\t\t\treg = <0x0 0x83200000 0x0 0x400000>;\n"
            "\t\t\tno-map;\n"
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


def fix_initmem_and_tsens(root):
    """Two fixes for the deferred-probe Oops seen on 2026-11-29 17:5x.

    Symptom (build10, real pstore text):
        Unable to handle kernel paging request at virtual address c0e25918
        [c0e25918] *pgd=... (bad)
        Internal error: Oops: 8000000d [#0] SMP ARM
        Workqueue: events_unbound deferred_probe_work_func
        PC is at init_common+0x0/0x558
        LR is at tsens_probe+0x148/0x4a8
        note: kworker/u16:2[57] exited with irqs disabled

    c0e25918 lies inside __init_begin..__init_end (0xc0e00000..0xc0f00000),
    i.e. init_common() is annotated __init but tsens_probe() calls it from
    deferred probe, which runs *after* free_initmem() unmapped and poisoned
    .init.text.  The oopsing deferred-probe worker dies, so every other
    deferred device (-517 EPROBE_DEFER) is never retried -> no block devices.

    Fix A (proper): drop __init from init_common() and its prototype.
    Fix B (belt and braces, for this debug kernel only): make free_initmem()
    a no-op so .init.text stays mapped; costs 1.2MB of RAM and masks every
    other "init function called from probe" bug in the tree.
    """
    qcom = os.path.join(root, "drivers/thermal/qcom")
    changed = 0
    for fn in ("tsens-common.c", "tsens.h"):
        p = os.path.join(qcom, fn)
        if not os.path.exists(p):
            continue
        s = open(p).read()
        n = s.replace("__init init_common", "init_common")
        if n != s:
            open(p, "w").write(n)
            changed += 1
            print("[patch32] %s: removed __init from init_common" % fn)

    p = os.path.join(root, "arch/arm/mm/init.c")
    if os.path.exists(p):
        s = open(p).read()
        anchor = "void free_initmem(void)\n{"
        if anchor in s and "WB32 debug: keep .init.text" not in s:
            s = s.replace(
                anchor,
                "void free_initmem(void)\n{\n"
                "\t/* WB32 debug: keep .init.text mapped and unpoisoned so\n"
                "\t * deferred probe cannot jump into freed init memory.\n"
                "\t */\n\treturn;\n", 1)
            open(p, "w").write(s)
            changed += 1
            print("[patch32] arch/arm/mm/init.c: free_initmem() disabled")
    print("[patch32] initmem/tsens fixes applied: %d file(s)" % changed)


def keep_mdss_power(root):
    """Keep the MDSS power domain (and thus MDP/DSI) alive across boot.

    Background (2026-11-29): lk2nd lights up the panel in the bootloader and
    leaves MDP/DSI/backlight fully programmed.  But the mainline gcc driver
    initialises mdss_gdsc as an ordinary off-by-default GDSC, so the domain is
    powered down during boot and the hardware stops scanning the framebuffer:
    the panel keeps showing the last frame drawn by LK (frozen "ghost" image).

    For display debugging we want the bootloader state to survive, so mark the
    mdss GDSC ALWAYS_ON: gdsc_init() then powers it on and keeps it on
    (see drivers/clk/qcom/gdsc.c: "If ALWAYS_ON GDSCs are not ON, turn them ON").
    """
    p = os.path.join(root, "drivers/clk/qcom/gcc-msm8916.c")
    if not os.path.exists(p):
        print("[patch32] WARN: gcc-msm8916.c not found, skip mdss power keep")
        return
    s = open(p).read()
    if "WB32 debug: keep bootloader display alive" in s:
        print("[patch32] mdss ALWAYS_ON already applied")
        return

    old = ("static struct gdsc mdss_gdsc = {\n"
           "\t.gdscr = 0x4d078,\n"
           "\t.pd = {\n"
           "\t\t.name = \"mdss\",\n"
           "\t},\n"
           "\t.pwrsts = PWRSTS_OFF_ON,\n"
           "};")
    new = ("static struct gdsc mdss_gdsc = {\n"
           "\t.gdscr = 0x4d078,\n"
           "\t.pd = {\n"
           "\t\t.name = \"mdss\",\n"
           "\t},\n"
           "\t.pwrsts = PWRSTS_OFF_ON,\n"
           "\t/* WB32 debug: keep bootloader display alive */\n"
           "\t.flags = ALWAYS_ON,\n"
           "};")
    if old not in s:
        print("[patch32] WARN: mdss_gdsc definition not matched, skip")
        return
    open(p, "w").write(s.replace(old, new, 1))
    print("[patch32] gcc-msm8916.c: mdss_gdsc marked ALWAYS_ON")


def add_splashfb(root):
    """Install the bootloader-framebuffer takeover driver.

    Mainline has no driver for the Y21L panel, so the kernel never touches
    the display: the bootloader programmes MDP/DSI, draws a splash and the
    panel then shows that frame forever.  msm8916_splashfb inherits the
    still-running pipeline, exposes it as /dev/fb0 and re-arms CTL_START
    periodically so that anything written into the buffer reaches the panel.

    The driver is compiled in unconditionally when CONFIG_FB is enabled; no
    Kconfig symbol is added on purpose so the patch stays a small,
    self-contained file copy plus one Makefile line.
    """
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "msm8916_splashfb.c")
    if not os.path.exists(src):
        fail("missing " + src)
    fbdir = os.path.join(root, "drivers/video/fbdev")
    if not os.path.isdir(fbdir):
        fail("missing " + fbdir)
    dst = os.path.join(fbdir, "msm8916-splashfb.c")
    with open(src, "rb") as f:
        body = f.read()
    with open(dst, "wb") as f:
        f.write(body)
    print("[patch32] installed %s (%d bytes)" % (dst, len(body)))

    mk = os.path.join(fbdir, "Makefile")
    s = open(mk).read()
    entry = "obj-$(CONFIG_FB) += msm8916-splashfb.o"
    if entry in s:
        print("[patch32] splashfb Makefile entry already present")
        return
    if not s.endswith("\n"):
        s += "\n"
    s += "\n# WB32 debug: reuse the bootloader display pipeline\n" + entry + "\n"
    with open(mk, "w") as f:
        f.write(s)
    print("[patch32] fbdev/Makefile updated")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        fail("usage: mainline32_patch.py <linux-tree>")
    patch(sys.argv[1])
    fix_initmem_and_tsens(sys.argv[1])
    keep_mdss_power(sys.argv[1])
    add_splashfb(sys.argv[1])

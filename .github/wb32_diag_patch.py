#!/usr/bin/env python3
"""WB32 DDR black-box diagnostic probes for msm8916-mainline (wip/msm8916/7.0).

Why this exists
---------------
ramoops (0x9ff80000) is bit-flipped / mixed-old-new on this device, and the
kernel-log-to-eMMC thread cannot open /dev/mmcblk0p30 because eMMC never
leaves -EPROBE_DEFER.  The one channel that IS reliable is the low DDR range
0x9f000xxx: the klog thread's mark at 0x9f000180 read back cleanly after a
watchdog warm-reset.

This patch turns that low DDR range into a black box.  Each key point writes a
32-bit magic to a fixed physical address.  After a watchdog/hard reset returns
to lk1st fastboot, the operator reads them with:

    fastboot oem debug readl 0x9f000100
    ...

Because paging_init() has NOT run at start_kernel entry, a raw __va() write
there would data-abort.  wb32_mark() therefore gates DDR writes behind a
"ddr_ready" flag that is set at setup_arch_done (paging_init is called from
setup_arch).  Before that, probes are printk-only.

DDR map (all values are 32-bit LE, survive warm reset back to LK):
    0x9f000100 .. 0x9f00015c   stage words (0xA10000xx), from probe32_patch
    0x9f000160                 current initcall level word (0xCC0000LL)
    0x9f000164                 address of the initcall currently running
    0x9f000168                 running initcall sequence number
    0x9f00016c                 last COMPLETED initcall word (0xDD0000LL)
    0x9f000170                 idle-enter marker (0xE1000000 | cpu)
    0x9f000174                 cpuidle_enter_state call count
    0x9f000180                 klog thread seq (from wb32_klog_patch)

Idempotent: re-running does nothing if the marker is present.

Input: path to the mlinux32 kernel tree.
"""
import os
import re
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else 'mlinux32'
MAIN = os.path.join(ROOT, 'init', 'main.c')
CPUIDLE = os.path.join(ROOT, 'drivers', 'cpuidle', 'cpuidle.c')
MARK = 'WB32_DIAG: blackbox probes active'


def fail(msg):
    print('[wb32_diag] ERROR: ' + msg)
    sys.exit(1)


# ---- part 1: upgrade wb32_mark to write DDR after paging is ready, and add
#             initcall-level tracing helpers.  Injected into init/main.c. ----
HELPERS = r'''
/* ---- WB32 DDR black-box helpers (injected by wb32_diag_patch.py) ---- */
#include <linux/export.h>
#include <asm/io.h>
#include <asm/barrier.h>
#include <asm/cacheflush.h>
static int wb32_ddr_ready;

/* __va(0x9f000xxx) is CACHED on ARM32: a plain store lands in dcache and is
 * LOST across a warm reset unless explicitly flushed.  Without this flush
 * the black-box slots show random bit-flips / holes -- exactly what we saw.
 */
static inline void wb32_ddr_write(unsigned long phys, unsigned int val)
{
	*(volatile unsigned int *)__va(phys) = val;
	dsb(sy);
	flush_cache_all();
}

/* non-__init variant so runtime code (cpuidle) can call it too */
void wb32_diag_writel(unsigned long phys, unsigned int val)
{
	wb32_ddr_write(phys, val);
}
EXPORT_SYMBOL_GPL(wb32_diag_writel);

static unsigned int wb32_ic_seq;
static void __init wb32_ic_enter(int level, unsigned long fn_addr)
{
	wb32_ddr_write(0x9f000160UL, 0xcc000000U | (unsigned int)level);
	wb32_ddr_write(0x9f000164UL, (unsigned int)fn_addr);
	wb32_ddr_write(0x9f000168UL, ++wb32_ic_seq);
	pr_err("WB32_DIAG: IC enter lvl=%d fn=0x%08x seq=%u\n",
	       level, (unsigned int)fn_addr, wb32_ic_seq);
}

static void __init wb32_ic_exit(int level)
{
	wb32_ddr_write(0x9f00016cUL, 0xdd000000U | (unsigned int)level);
}
/* ---- end WB32 DDR black-box helpers ---- */
'''


def patch_main(s):
    # 1a) replace the printk-only wb32_mark body with a DDR-writing one.
    old_fn = '''static void __init wb32_mark(unsigned long phys, unsigned int magic, const char *tag)
{
\t(void)phys;
\tpr_err("WB32:%s=0x%08x\\n", tag, magic);
}'''
    new_fn = '''static void __init wb32_mark(unsigned long phys, unsigned int magic, const char *tag)
{
\tif (magic == 0xA1000002U)
\t\twb32_ddr_ready = 1;      /* setup_arch() ran paging_init() */
\tif (wb32_ddr_ready && phys)
\t\twb32_ddr_write(phys, magic);
\tpr_err("WB32:%s=0x%08x\\n", tag, magic);
}'''
    if old_fn in s:
        s = s.replace(old_fn, new_fn, 1)
    elif new_fn in s:
        pass
    else:
        fail('wb32_mark body not found (probe32_patch not applied?)')

    # 1b) insert helpers right before wb32_mark definition (only once).
    if 'static int wb32_ddr_ready;' not in s:
        idx = s.find('static void __init wb32_mark(')
        if idx < 0:
            fail('wb32_mark definition not found for helper insert')
        s = s[:idx] + HELPERS + '\n' + s[idx:]

    # 1c) trace every individual initcall inside do_initcall_level().
    #     Kernels differ: some call do_one_initcall(*fn), newer ones
    #     do_one_initcall(initcall_from_entry(fn)).  Match either, capture the
    #     argument verbatim so the address we log is the real initcall address.
    import re
    if 'wb32_ic_enter(level,' in s:
        pass  # already injected
    else:
        m = re.search(r'\n([\t ]*)do_one_initcall\(([^;]+)\);', s)
        if not m:
            fail('do_one_initcall(...) anchor not found')
        ind = m.group(1)
        arg = m.group(2).strip()
        repl = ('\n%swb32_ic_enter(level, (unsigned long)(%s));'
                '\n%sdo_one_initcall(%s);'
                '\n%swb32_ic_exit(level);' % (ind, arg, ind, arg, ind))
        s = s[:m.start()] + repl + s[m.end():]

    # 1d) one-time announcement so we can confirm the patch is live in dmesg.
    if MARK not in s:
        anchor = '\tconsole_init();'
        if anchor in s:
            s = s.replace(anchor,
                          '\tpr_err("' + MARK + '\\n");\n' + anchor, 1)
        else:
            s += '\n/* ' + MARK + ' */\n'
    return s


# ---- part 2: mark cpuidle_enter_state calls (the current hang point). ----
def patch_cpuidle(s):
    # count each entry into cpuidle_enter_state; after a reset the count tells
    # us whether idle was reached at all, and 0x9f000170 says which cpu.
    needle = 'static int cpuidle_enter_state(struct cpuidle_device *dev,'
    if needle not in s:
        return s, False
    lines = s.split('\n')
    idx = None
    for i, l in enumerate(lines):
        if needle in l and ';' not in l:
            idx = i
            break
    if idx is None:
        return s, False
    # find opening brace
    k = None
    for i in range(idx, min(idx + 10, len(lines))):
        if lines[i].strip() == '{':
            k = i
            break
    if k is None:
        return s, False
    if 'WB32_DIAG: cpuidle enter' in s:
        return s, False
    ins = [
        '\textern void wb32_diag_writel(unsigned long phys, unsigned int val);',
        '\twb32_diag_writel(0x9f000170UL, 0xe1000000U); /* idle enter reached */',
        '\twb32_diag_writel(0x9f000174UL, 0xf1000000U); /* entered cpuidle_enter_state */',
        '\tpr_err("WB32_DIAG: cpuidle enter\\n");',
    ]
    lines[k + 1:k + 1] = ins
    return '\n'.join(lines), True



# ---- part 3: fine-grained trace inside do_basic_setup().  The black-box
#             stopped at stage 8 (do_basic_setup entry) and never reached
#             stage 9 (do_initcalls entry), so we mark each call in between. ----
BASIC_SLOTS = [0x9f000190, 0x9f000194, 0x9f000198, 0x9f00019c,
               0x9f0001a0, 0x9f0001a4, 0x9f0001a8, 0x9f0001ac]


def patch_basic_setup(s):
    if 'WB32_DIAG: basic_step1' in s:
        return s, False
    m = re.search(r'(static void __init do_basic_setup\(void\)\s*\n\{)(.*?)(\n\})', s, re.S)
    if not m:
        return s, False
    body = m.group(2)
    lines = body.split('\n')
    out = []
    n = 0
    for ln in lines:
        # mark before each simple statement call: "\tfoo();"
        mm = re.match(r'^(\t+)([A-Za-z_][A-Za-z0-9_]*)\(\);\s*$', ln)
        if mm and n < len(BASIC_SLOTS):
            ind = mm.group(1)
            name = mm.group(2)
            slot = BASIC_SLOTS[n]
            out.append(ind + 'wb32_mark(0x%08xUL, 0xb100000%dU, "basic_step%d:%s");'
                       % (slot, n + 1, n + 1, name))
            n += 1
        out.append(ln)
    # final slot: reached end of do_basic_setup body (just before do_initcalls)
    if 0x9f0001b0 not in BASIC_SLOTS and n < len(BASIC_SLOTS):
        slot = BASIC_SLOTS[n]
        out.append('\twb32_mark(0x%08xUL, 0xb9000000U, "basic_body_done");' % slot)
    new = m.group(1) + '\n'.join(out) + m.group(3)
    return s[:m.start()] + new + s[m.end():], True


def main():
    s = open(MAIN).read()
    s = patch_main(s)
    s, did_basic = patch_basic_setup(s)
    open(MAIN, 'w').write(s)
    print('[wb32_diag] init/main.c: DDR blackbox + per-initcall tracing injected')
    if did_basic:
        print('[wb32_diag] do_basic_setup fine-grained steps injected')

    if os.path.exists(CPUIDLE):
        c = open(CPUIDLE).read()
        c2, did = patch_cpuidle(c)
        if did:
            open(CPUIDLE, 'w').write(c2)
            print('[wb32_diag] cpuidle.c: cpuidle_enter_state marker injected')
        else:
            print('[wb32_diag] cpuidle.c: marker skipped (anchor not found or already present)')
    else:
        print('[wb32_diag] cpuidle.c not found, skipped')

    print('[wb32_diag] DDR map after warm reset (fastboot oem debug readl):')
    for a, name in [
        (0x9f000100, 'start_kernel'), (0x9f000104, 'setup_arch_done'),
        (0x9f000108, 'console_init_done'), (0x9f00010c, 'rest_init'),
        (0x9f000110, 'kernel_init_freeable'), (0x9f000140, 'initcalls_ret'),
        (0x9f000144, 'basic_ret'), (0x9f000148, 'wait_initramfs'),
        (0x9f000158, 'free_initmem'), (0x9f00015c, 'run_init_process'),
        (0x9f000160, 'CUR initcall level (0xCC0000LL)'),
        (0x9f000164, 'CUR initcall fn address'),
        (0x9f000168, 'initcall seq'),
        (0x9f00016c, 'last COMPLETED initcall level (0xDD0000LL)'),
        (0x9f000170, 'idle enter (0xE10000cpu)'),
        (0x9f000174, 'cpuidle_enter_state marker'),
        (0x9f000180, 'klog seq'),
        (0x9f000190, 'do_basic_setup step1'),
        (0x9f000194, 'do_basic_setup step2'),
        (0x9f000198, 'do_basic_setup step3'),
        (0x9f00019c, 'do_basic_setup step4'),
        (0x9f0001a0, 'do_basic_setup step5'),
    ]:
        print('  0x%08x  %s' % (a, name))


if __name__ == '__main__':
    main()

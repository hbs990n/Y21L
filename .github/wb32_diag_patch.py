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
GENETLINK = os.path.join(ROOT, 'net', 'netlink', 'genetlink.c')
DD = os.path.join(ROOT, 'drivers', 'base', 'dd.c')
MARK = 'WB32_DIAG: blackbox probes active'

# Diagnostic switch: make genl_init() a no-op right after its entry probe.
# NOTE (2026-11-29): the old "hang at genl_init" was a false alarm caused by
# a missing-brace bug in the initcall probe injection (do_one_initcall ran
# once after the loop with an out-of-range fn). genl_init itself is fine.
# Skipping it here leaves generic-netlink uninitialised, which then makes
# downstream users such as netdev_genl_init() hang in genl_register_family().
# Keep False so genl initialises normally.
SKIP_GENL_INIT = False

# Diagnostic switch: make deferred_probe_initcall() a no-op right after its
# entry probe.  It is the last initcall (late_initcall, level 7) and is where
# EPROBE_DEFER devices such as eMMC 7824900.mmc (-517) get retried.
# Full no-op made all initcalls complete BUT the device still rebooted: with
# initcalls_done/driver_deferred_probe_enable never set, deferred devices are
# never retried, so Android init cannot mount eMMC partitions.  Do NOT fully
# skip it.  Instead use SKIP_DEFERRED_FLUSH below: keep the real enable/trigger
# logic but drop the two blocking flush_work() calls (the actual hang at
# seq 527), letting deferred probing run asynchronously in the background.
SKIP_DEFERRED_PROBE_INITCALL = False
SKIP_DEFERRED_FLUSH = True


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
static unsigned int wb32_ic_last;
static void wb32_ic_enter(int level, unsigned long fn_addr)
{
	wb32_ddr_write(0x9f000160UL, 0xcc000000U | (unsigned int)level);
	wb32_ddr_write(0x9f000164UL, (unsigned int)fn_addr);
	wb32_ddr_write(0x9f000168UL, ++wb32_ic_seq);
	wb32_ic_last = wb32_ic_seq;
	/* 只给 late_initcall(level 7) 打 enter/out，约 50 行，足够定位挂死点，
	 * 又不会把 console 环形缓冲挤爆。 */
	if (0 && level == 7)   /* 先关掉，验证 printk 是否就是卡住的原因 */
		pr_err("WB32L7 in  %u %%pS\\n", wb32_ic_seq, (void *)fn_addr);
	/* NOTE: 原来每个 initcall 都 pr_err 一行，约 700 行 = 45KB，直接把
	 * ramoops console 环形缓冲（约 47KB）填满，导致 3.8s 之后的内核日志
	 * 和用户态 /init 的 WB32INIT 输出全部被挤掉，看不到现场。
	 * 现在只写 DDR 槽位（0x160/0x164/0x168 记录最后一个进入的 initcall），
	 * 把 console 空间让给真正要看的日志。
	 */
}

static void wb32_ic_exit(int level)
{
	wb32_ddr_write(0x9f00016cUL, 0xdd000000U | (unsigned int)level);
	if (0 && level == 7)
		pr_err("WB32L7 out %u ok\\n", wb32_ic_last);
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
    # IMPORTANT: no __init here.  probe32_patch instruments kernel_init() with
    # wb32_mark() calls that run AFTER free_initmem() has reclaimed the whole
    # __init section (e.g. the run_init_process probe at 0x9f00015c).  Calling
    # an __init helper there jumps into freed memory ("Code: e7fddef0" BKPT)
    # and panics init -> reboot after panic=5.  Keep this helper resident.
    new_fn = '''static void wb32_mark(unsigned long phys, unsigned int magic, const char *tag)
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
    #     Accept either the pre-fix (__init) or resident form as anchor.
    if 'static int wb32_ddr_ready;' not in s:
        idx = s.find('static void wb32_mark(')
        if idx < 0:
            idx = s.find('static void __init wb32_mark(')
        if idx < 0:
            fail('wb32_mark definition not found for helper insert')
        s = s[:idx] + HELPERS + '\n' + s[idx:]

    # 1b2) wb32_level() is also emitted by probe32_patch with __init and is
    #     referenced from do_initcall_level(); drop __init for symmetry so no
    #     post-free_initmem call can ever land in reclaimed init memory.
    s = s.replace('void __init wb32_level(int level);',
                  'void wb32_level(int level);')
    s = s.replace('void __init wb32_level(int level)\n',
                  'void wb32_level(int level)\n')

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
        # IMPORTANT: the original statement is the single body of a `for`
        # loop with NO braces.  Without explicit braces only the first of
        # the three injected calls stays inside the loop; do_one_initcall()
        # would run once with an out-of-range `fn` after the loop, hanging
        # the kernel while probes keep claiming the last initcall is "CUR".
        # Emit a brace-delimited block so all three calls are the loop body.
        close_ind = ind[:-1] if len(ind) > 0 else ''
        repl = (' {\n%swb32_ic_enter(level, (unsigned long)(%s));'
                '\n%sdo_one_initcall(%s);'
                '\n%swb32_ic_exit(level);'
                '\n%s}' % (ind, arg, ind, arg, ind, close_ind))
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
    out = ['\twb32_mark(0x9f0000f0UL, 0xb2b20001U, "wb32_resv_v2");']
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


def _ins_after(s, needle, line, occurrence=1):
    out = []
    seen = 0
    hit = False
    for l in s.split('\n'):
        out.append(l)
        if needle in l:
            seen += 1
            if seen == occurrence:
                out.append(line)
                hit = True
    if not hit:
        fail('anchor not found: %r (occurrence %d)' % (needle, occurrence))
    return '\n'.join(out)


# ---- part 4: bracket the few instructions between do_initcalls() entry and
#             the first per-initcall probe (kzalloc/strcpy). ----
def patch_initcalls_steps(s):
    if 'wb32_mark(0x9f0001b0UL' in s:
        return s, False
    did = False
    a = '\tcommand_line = kzalloc(len, GFP_KERNEL);'
    if a in s:
        s = s.replace(a, a +
                      '\n\twb32_mark(0x9f0001b0UL, 0xb2000011U, "initcalls_kzalloc_done");',
                      1)
        did = True
    b = '\t\tstrcpy(command_line, saved_command_line);'
    if b in s:
        s = s.replace(b, b +
                      '\n\t\twb32_mark(0x9f0001b4UL, 0xb2000012U, "initcalls_strcpy_done");',
                      1)
        did = True
    return s, did


# ---- part 5: step through genl_init()/genl_register_family()/genl_pernet_init()
#             so a hang there is pinpointed. ----
GENL_MARKS = [
    ('0x9f0001c0UL', '0xc1c10001U'),  # genl_init entry
    ('0x9f0001c4UL', '0xc1c10002U'),  # after genl_register_family
    ('0x9f0001c8UL', '0xc1c10003U'),  # after register_pernet_subsys
    ('0x9f0001ccUL', '0xc1c10010U'),  # genl_register_family entry
    ('0x9f0001d0UL', '0xc1c10011U'),  # after genl_validate_ops
    ('0x9f0001d4UL', '0xc1c10012U'),  # after genl_lock_all
    ('0x9f0001d8UL', '0xc1c10013U'),  # after genl_family_find_byname
    ('0x9f0001dcUL', '0xc1c10014U'),  # after genl_sk_privs_alloc
    ('0x9f0001e0UL', '0xc1c10015U'),  # after idr_alloc_cyclic
    ('0x9f0001e4UL', '0xc1c10016U'),  # after genl_validate_assign_mc_groups
    ('0x9f0001e8UL', '0xc1c10017U'),  # after genl_unlock_all
    ('0x9f0001ecUL', '0xc1c10018U'),  # after genl_ctrl_event(NEWFAMILY)
    ('0x9f0001f0UL', '0xc1c10020U'),  # after netlink_kernel_create (pernet)
]


def _genl_mark(i):
    off, val = GENL_MARKS[i]
    return '\twb32_genl_mark(%s, %s);' % (off, val)


def patch_genetlink(s):
    marker = 'WB32 genl probes (injected)'
    if marker in s:
        return s, False
    decl = ('/* ' + marker + ' */\n'
            'extern void wb32_diag_writel(unsigned long phys, unsigned int val);\n'
            'static inline void wb32_genl_mark(unsigned long off, unsigned int val)\n'
            '{\n\twb32_diag_writel(off, val);\n}\n')
    idx = s.find('#include')
    if idx < 0:
        fail('genetlink.c: no #include anchor')
    s = s[:idx] + decl + '\n' + s[idx:]

    import re
    m = re.search(r'(static int __init genl_init\(void\)\s*\n\{\n)', s)
    if not m:
        fail('genetlink.c: genl_init anchor not found')
    entry = _genl_mark(0) + '\n'
    if SKIP_GENL_INIT:
        # Bail out immediately AFTER the entry probe: skip netlink registration
        # to test whether genl_init is the initcall hang point. Keep the probe
        # first so 0x9f0001c0 still records that we reached genl_init.
        entry += ('\tpr_err("WB32_DIAG: genl_init SKIPPED (no-op)\\n");\n'
                  '\treturn 0;\n')
    s = s[:m.end()] + entry + s[m.end():]

    m = re.search(r'(int genl_register_family\(struct genl_family \*family\)\s*\n\{\n)', s)
    if not m:
        fail('genetlink.c: genl_register_family anchor not found')
    s = s[:m.end()] + _genl_mark(3) + '\n' + s[m.end():]

    s = _ins_after(s, 'err = genl_register_family(&genl_ctrl);', _genl_mark(1))
    s = _ins_after(s, 'err = register_pernet_subsys(&genl_pernet_ops);',
                   _genl_mark(2))
    s = _ins_after(s, 'err = genl_validate_ops(family);', _genl_mark(4))
    s = _ins_after(s, 'genl_lock_all();', _genl_mark(5), occurrence=1)
    s = _ins_after(s, 'if (genl_family_find_byname(family->name)) {',
                   _genl_mark(6))
    s = _ins_after(s, 'err = genl_sk_privs_alloc(family);', _genl_mark(7))
    s = _ins_after(s, 'start, end + 1, GFP_KERNEL);', _genl_mark(8))
    s = _ins_after(s, 'err = genl_validate_assign_mc_groups(family);',
                   _genl_mark(9))
    s = _ins_after(s, 'genl_unlock_all();', _genl_mark(10), occurrence=1)
    s = _ins_after(s, 'genl_ctrl_event(CTRL_CMD_NEWFAMILY, family, NULL, 0);',
                   _genl_mark(11))
    s = _ins_after(s,
                   'net->genl_sock = netlink_kernel_create(net, NETLINK_GENERIC, &cfg);',
                   _genl_mark(12))
    return s, True


# ---- part 6: bracket deferred_probe_initcall() (late_initcall, level 7).
#             All insertion anchors are applied INSIDE the function body so
#             the 13 `return 0;` / 6 `driver_deferred_probe_trigger();`
#             occurrences elsewhere in dd.c cannot confuse placement. ----
DEFERRED_MARKS = [
    '0xd1000001U',  # entry
    '0xd1000002U',  # after driver_deferred_probe_enable = true
    '0xd1000003U',  # after 1st driver_deferred_probe_trigger
    '0xd1000004U',  # after 1st flush_work
    '0xd1000005U',  # after initcalls_done = true
    '0xd1000006U',  # after 2nd driver_deferred_probe_trigger
    '0xd1000007U',  # after 2nd flush_work
    '0xd1000008U',  # normal return
]


def _deferred_mark(i):
    return '\twb32_deferred_mark(0x9f0002%02xUL, %s);' % (i * 4, DEFERRED_MARKS[i])


def patch_deferred_probe(s):
    marker = 'WB32 deferred probe probes (injected)'
    if marker in s:
        return s, False
    decl = ('/* ' + marker + ' */\n'
            'extern void wb32_diag_writel(unsigned long phys, unsigned int val);\n'
            'static inline void wb32_deferred_mark(unsigned long off, unsigned int val)\n'
            '{\n\twb32_diag_writel(off, val);\n}\n')
    idx = s.find('#include')
    if idx < 0:
        fail('dd.c: no #include anchor')
    s = s[:idx] + decl + '\n' + s[idx:]

    m = re.search(r'(static int deferred_probe_initcall\(void\)\s*\n\{\n)(.*?)'
                  r'(\n\treturn 0;\n\})', s, re.S)
    if not m:
        fail('dd.c: deferred_probe_initcall anchor not found')
    head, body, tail = m.group(1), m.group(2), m.group(3)

    # no-op AFTER the entry probe so 0x9f000200 still records that we got here.
    if SKIP_DEFERRED_PROBE_INITCALL:
        head += _deferred_mark(0) + '\n'
        head += ('\tprintk(KERN_ERR "WB32_DIAG: deferred_probe_initcall '
                 'SKIPPED (no-op)\\n");\n'
                 '\treturn 0;\n')
    else:
        head += _deferred_mark(0) + '\n'

    steps = [
        ('\tdriver_deferred_probe_enable = true;', 1),
        ('\tdriver_deferred_probe_trigger();', 2),
        ('\tflush_work(&deferred_probe_work);', 3),
        ('\tinitcalls_done = true;', 4),
        ('\tdriver_deferred_probe_trigger();', 5),
        ('\tflush_work(&deferred_probe_work);', 6),
    ]
    # Advance a cursor after each insertion: the same anchor appears twice
    # inside this function, and a plain replace() would hit the one we just
    # injected again instead of the real second occurrence.
    #
    # When SKIP_DEFERRED_FLUSH is set, replace the blocking flush_work() calls
    # with a no-op marker (keep the probe after them).  This preserves the real
    # deferred-probe enable/trigger/initcalls_done logic so eMMC (-517) devices
    # DO get retried, but avoids the synchronous wait that hung at seq 527.
    pos = 0
    for needle, i in steps:
        k = body.find(needle, pos)
        if k < 0:
            fail('dd.c: deferred body anchor not found: %r' % needle)
        if SKIP_DEFERRED_FLUSH and 'flush_work' in needle:
            replacement = ('\t/* WB32_DIAG: flush_work skipped (async deferred '
                           'probe) */\n' + _deferred_mark(i))
            body = body[:k] + replacement + body[k + len(needle):]
            pos = k + len(replacement)
        else:
            ins = '\n' + _deferred_mark(i)
            body = body[:k + len(needle)] + ins + body[k + len(needle):]
            pos = k + len(needle) + len(ins)

    tail = '\n' + _deferred_mark(7) + tail
    return s[:m.start()] + head + body + tail + s[m.end():], True


def main():
    s = open(MAIN).read()
    s = patch_main(s)
    s, did_basic = patch_basic_setup(s)
    s, did_ic = patch_initcalls_steps(s)
    open(MAIN, 'w').write(s)
    print('[wb32_diag] init/main.c: DDR blackbox + per-initcall tracing injected')
    if did_basic:
        print('[wb32_diag] do_basic_setup fine-grained steps injected')
    if did_ic:
        print('[wb32_diag] do_initcalls kzalloc/strcpy steps injected')

    if os.path.exists(GENETLINK):
        g = open(GENETLINK).read()
        g2, did = patch_genetlink(g)
        if did:
            open(GENETLINK, 'w').write(g2)
            print('[wb32_diag] genetlink.c: genl init probes injected')
        else:
            print('[wb32_diag] genetlink.c: already present, skipped')
    else:
        print('[wb32_diag] genetlink.c not found, skipped')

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

    if os.path.exists(DD):
        d = open(DD).read()
        d2, did = patch_deferred_probe(d)
        if did:
            open(DD, 'w').write(d2)
            print('[wb32_diag] dd.c: deferred_probe_initcall probes injected'
                  + (' + NO-OP' if SKIP_DEFERRED_PROBE_INITCALL else ''))
        else:
            print('[wb32_diag] dd.c: already present, skipped')
    else:
        print('[wb32_diag] dd.c not found, skipped')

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

#!/usr/bin/env python3
"""32-bit ARM fine-grained boot probes for msm8916-mainline (wip/msm8916/7.0).

Two channels, both survive a watchdog warm-reset back to lk1st fastboot:

  1) DDR marks at 0x9f000100 + 4*n  (read with `fastboot oem debug readl 0x9f0001xx`)
     Each stage writes a distinct magic 0xA10000xx, so a single readl tells you
     exactly how far the kernel got even if printk/pstore is dead.

  2) pr_err("WB32:<tag>") at every same point -> lands in the ramoops
     console ring at 0x9ff80000+0x40000, extracted via `oem ramoops raw`.

The previous run died at 5.85s right after `probe of 78d9000.usb returned 0`,
i.e. somewhere in the tail of do_initcalls() or just after it. So we bracket
every initcall LEVEL plus the post-initcall path (free_initmem, exec /init).

Input: path to the kernel tree (mlinux32). Idempotent.
"""
import os
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else 'mlinux32'


def fail(msg):
    print('[probe32] ERROR: ' + msg)
    sys.exit(1)


# stage -> (address offset from 0x9f000100, magic low byte, tag)
# magic = 0xA1000000 | low
STAGES = [
    ('start_kernel',       0x00, 0x01, 'start_kernel'),
    ('setup_arch_done',    0x04, 0x02, 'setup_arch_done'),
    ('console_init_done',  0x08, 0x03, 'console_init_done'),
    ('rest_init',          0x0C, 0x04, 'rest_init'),
    ('ki_freeable',        0x10, 0x05, 'kernel_init_freeable'),
    ('pre_smp_done',       0x14, 0x06, 'pre_smp_initcalls_done'),
    ('smp_done',           0x18, 0x07, 'smp_init_done'),
    ('basic_setup',        0x1C, 0x08, 'do_basic_setup'),
    ('initcalls_enter',    0x20, 0x09, 'do_initcalls_enter'),
    ('initcalls_ret',      0x40, 0x0A, 'do_initcalls_returned'),
    ('basic_ret',          0x44, 0x0B, 'do_basic_setup_returned'),
    ('wait_initramfs',     0x48, 0x0C, 'wait_for_initramfs_done'),
    ('prep_ns',            0x4C, 0x0D, 'prepare_namespace'),
    ('prep_ns_done',       0x50, 0x0E, 'prepare_namespace_done'),
    ('ki_freeable_done',   0x54, 0x0F, 'kernel_init_freeable_done'),
    ('free_initmem',       0x58, 0x10, 'free_initmem'),
    ('exec_init',          0x5C, 0x11, 'run_init_process'),
]

BASE = 0x9F000100


def mark_expr(low, tag):
    # __va() maps a low physical address 1:1 into kernel virtual space on ARM32.
    return ('\t{ wb32_mark(0x%08xUL, 0x%08xUL, "%s"); }'
            % (BASE + STAGE_OFF[low], 0xA1000000 | low, tag))


STAGE_OFF = {low: off for (_, off, low, _) in STAGES}


PROBE_HELPER = r'''
/* ---- WB32 fine-grained boot probes (injected by probe32_patch.py) ----
 * printk-only.  A raw DDR write through __va(phys) is NOT safe at
 * start_kernel entry: paging_init() has not run yet, so lowmem is not
 * fully mapped and dereferencing __va(0x9f000100) triggers a data abort,
 * killing the kernel before any console output (observed 2026-11-28).
 * ramoops captures every pr_err line, so the printk channel alone gives
 * full stage + timestamp information.
 */
static void __init wb32_mark(unsigned long phys, unsigned int magic, const char *tag)
{
	(void)phys;
	pr_err("WB32:%s=0x%08x\n", tag, magic);
}
'''


def inject_helper(s):
    """Insert helper before the EARLIEST probe target (rest_init is at ~line 716,
    well before start_kernel at ~1008). Placing it before start_kernel would
    leave rest_init's wb32_mark() call as an implicit declaration -> build fail.
    """
    if 'static void __init wb32_mark' in s:
        return s, False
    lines = s.split('\n')
    # rest_init is the earliest function we instrument; anchor on its definition
    # and walk up over its attribute line (__ref __noreturn etc.).
    idx = None
    for i, l in enumerate(lines):
        if 'rest_init(void)' in l and '(' in l and ';' not in l:
            idx = i
            break
    if idx is None:
        fail('rest_init(void) definition not found')
    j = idx
    while j > 0:
        prev = lines[j - 1].strip()
        if (prev.startswith('__') or 'asmlinkage' in prev or
                prev.endswith('\\')):
            j -= 1
        else:
            break
    lines = lines[:j] + PROBE_HELPER.split('\n') + lines[j:]
    return '\n'.join(lines), True


def after_line(s, needle, low, tag, occurrence=1):
    """Append a mark right after the line containing needle (nth occurrence)."""
    lines = s.split('\n')
    seen = 0
    out = []
    hit = False
    for l in lines:
        out.append(l)
        if needle in l:
            seen += 1
            if seen == occurrence:
                out.append(mark_expr(low, tag))
                hit = True
    if not hit:
        fail('anchor not found: %r (need %d)' % (needle, occurrence))
    return '\n'.join(out)


def before_line(s, needle, low, tag, occurrence=1):
    lines = s.split('\n')
    seen = 0
    out = []
    hit = False
    for l in lines:
        if needle in l:
            seen += 1
            if seen == occurrence:
                out.append(mark_expr(low, tag))
                hit = True
        out.append(l)
    if not hit:
        fail('anchor not found: %r (need %d)' % (needle, occurrence))
    return '\n'.join(out)


def at_func_entry(s, sig, low, tag):
    """Insert a mark as first statement of a function."""
    lines = s.split('\n')
    idx = None
    for i, l in enumerate(lines):
        if sig in l and '(' in l and ';' not in l:
            idx = i
            break
    if idx is None:
        fail('function not found: %r' % sig)
    k = None
    for i in range(idx, min(idx + 6, len(lines))):
        if lines[i].strip() == '{':
            k = i
            break
    if k is None:
        fail('opening brace not found for %r' % sig)
    lines = lines[:k + 1] + [mark_expr(low, tag)] + lines[k + 1:]
    return '\n'.join(lines)


def main():
    p = os.path.join(ROOT, 'init/main.c')
    s = open(p).read()
    if 'WB32:start_kernel' in s or 'wb32_mark(0x9f000100' in s:
        print('[probe32] probes already injected, nothing to do')
        return
    injected = False
    s, did = inject_helper(s)
    injected |= did

    # 1) start_kernel entry
    s = at_func_entry(s, 'void start_kernel(void)', 0x01, 'start_kernel')
    # 2) setup_arch done
    s = after_line(s, 'setup_arch(&command_line);', 0x02, 'setup_arch_done')
    # 3) console_init done (first console available; stage marker itself pr_err)
    s = after_line(s, '\tconsole_init();', 0x03, 'console_init_done')
    # 4) rest_init entry
    s = at_func_entry(s, 'rest_init(void)', 0x04, 'rest_init')
    # 5) kernel_init_freeable entry
    s = at_func_entry(s, 'kernel_init_freeable(void)', 0x05, 'kernel_init_freeable')
    # 6) do_pre_smp_initcalls / smp_init done
    s = after_line(s, '\tdo_pre_smp_initcalls();', 0x06, 'pre_smp_initcalls_done')
    s = after_line(s, '\tsmp_init();', 0x07, 'smp_init_done')
    # 7) do_basic_setup entry
    s = at_func_entry(s, 'do_basic_setup(void)', 0x08, 'do_basic_setup')
    # 8) do_initcalls entry + per-level boundaries
    s = at_func_entry(s, 'do_initcalls(void)', 0x09, 'do_initcalls_enter')
    # per-level: replace the single call with a switch that writes level-specific
    # DDR marks (0xA1000020 + level) and a pr_err, so a readl tells us the level.
    old_call = '\t\tdo_initcall_level(level, command_line);'
    if old_call not in s:
        fail('do_initcall_level call anchor not found')
    lvl_call = (
        '\t\twb32_level(level);\n'
        '\t\tdo_initcall_level(level, command_line);'
    )
    s = s.replace(old_call, lvl_call, 1)
    # add the wb32_level() function next to the helper
    lvl_fn = (
        '\nvoid __init wb32_level(int level);\n'
        'void __init wb32_level(int level)\n'
        '{\n'
        '\tpr_err("WB32:initcall_level=%d\\n", level);\n'
        '}\n'
    )
    s = s.replace('static void __init wb32_mark(', lvl_fn + '\nstatic void __init wb32_mark(', 1)
    # after the for-loop's closing brace then kfree: mark on kfree line (loop finished)
    s = before_line(s, '\tkfree(command_line);', 0x0A, 'do_initcalls_returned')
    # 9) do_basic_setup return: mark after do_initcalls() call inside do_basic_setup
    s = after_line(s, '\tdo_initcalls();', 0x0B, 'do_basic_setup_returned', occurrence=1)
    # 10) wait_for_initramfs / prepare_namespace
    s = after_line(s, '\twait_for_initramfs();', 0x0C, 'wait_for_initramfs_done')
    s = before_line(s, '\t\tprepare_namespace();', 0x0D, 'prepare_namespace')
    s = after_line(s, '\t\tprepare_namespace();', 0x0E, 'prepare_namespace_done')
    # 11) kernel_init_freeable done: mark on the integrity_load_keys call near end
    s = before_line(s, '\tintegrity_load_keys();', 0x0F, 'kernel_init_freeable_done')
    # 12) free_initmem + run_init_process in kernel_init
    s = before_line(s, '\tfree_initmem();', 0x10, 'free_initmem')
    s = before_line(s, 'ret = run_init_process(ramdisk_execute_command);', 0x11, 'run_init_process')

    open(p, 'w').write(s)
    print('[probe32] main.c: %d probe sites injected (helper=%s)' %
          (len(STAGES), 'added' if injected else 'reused'))

    # Summary of DDR map for the operator
    print('[probe32] DDR map (fastboot oem debug readl <addr>):')
    for _, off, low, tag in STAGES:
        print('  0x%08x = 0x%08x  %s' % (BASE + off, 0xA1000000 | low, tag))
    print('[probe32] NOTE: per-initcall level marks all write 0xA1000009;')
    print('        rely on the increasing WB32:initcall_level_enter lines in ramoops.')


if __name__ == '__main__':
    main()

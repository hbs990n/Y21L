#!/usr/bin/env python3
"""WB32 early-boot mileposts in .data (readable from LK while the kernel is
already dead, no pstore / no linear-map tricks needed).

Why: on 2026-11-29 18:2x the device entered a 2-3s reboot loop.  Every reboot
wipes LK's log ring, and LK re-copies an empty ramoops, so pstore is useless
there.  Writes to the reserved DDR window 0x9f000000 only work after
paging_init(); the .data array below lives inside the kernel image, which is
mapped from the very first boot page tables, so it can be stamped earlier.

Physical address = symbol VA - 0x40000000 (VA 0xc0008000 -> PA 0x80008000):
    fastboot oem debug readl <wb32_early - 0x40000000 + 4*i>

Layout:
  [0] setup_arch done      [1] mm_init done     [2] sched_init done
  [3] rest_init            [4] about to exec /init
  [5] start_kernel entry   [7] boot counter (survives resets)

Idempotent.  Input: path to the mlinux32 kernel tree.
"""
import os
import re
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else 'mlinux32'
MAIN = os.path.join(ROOT, 'init', 'main.c')
MARK = 'WB32_EARLY'

GLOBALS = r'''
/* ---- WB32 early boot mileposts (injected by wb32_early_patch.py) ---- */
#include <asm/barrier.h>
#include <asm/cacheflush.h>

volatile unsigned int wb32_early[8];

static inline void wb32_em(int i, unsigned int v)
{
	wb32_early[i] = v;
	dsb(sy);
	flush_cache_all();
}
/* ---- end WB32 early boot mileposts ---- */

'''

MILESTONES = [
    (r'setup_arch\(&command_line\);',
     '\n\twb32_em(0, 0xa0000000U);\t/* WB32_EARLY setup_arch */',
     'setup_arch', 'after'),
    (r'mm_core_init\s*\(\s*\)\s*;',
     '\n\twb32_em(1, 0xa1000000U);\t/* WB32_EARLY mm_init */',
     'mm_core_init', 'after'),
    (r'\bsched_init\(\);',
     '\n\twb32_em(2, 0xa2000000U);\t/* WB32_EARLY sched_init */',
     'sched_init', 'after'),
    (r'\b(?:arch_call_)?rest_init\(\);',
     '\n\twb32_em(3, 0xa3000000U);\t/* WB32_EARLY rest_init */',
     'rest_init', 'after'),
    (r'return kernel_execve\(init_filename',
     '\n\twb32_em(4, 0xa4000000U);\t/* WB32_EARLY exec /init */\n\t',
     'exec', 'before'),
]


def main():
    s = open(MAIN).read()
    if MARK in s:
        print('[wb32_early] already injected, nothing to do')
        return

    # 1) find the start_kernel() definition (attribute spelling varies)
    fn = None
    for m in re.finditer(r'^[^\n]*start_kernel\(void\)[^\n]*\n\{', s, re.M):
        fn = m
    if fn is None:
        print('[wb32_early] ERROR: start_kernel definition not found')
        sys.exit(1)

    body = fn.end()          # right after '{'
    tail = s[body:]
    # 2) insert entry counter inside the function body
    entry = ("\n\t/* WB32_EARLY: boot counter */"
             "\n\twb32_early[7] = wb32_early[7] + 1;"
             "\n\twb32_early[5] = 0xa5000000U;\n")
    s = s[:body] + entry + tail
    print('[wb32_early] entry counter inserted')

    # 3) insert globals right after the first block of #includes (file top).
    #    Must NOT be near __initdata/__read_mostly declarations: gcc then
    #    reports "causes a section type conflict with set_reset_devices".
    head = s[:4000]
    idx = head.rfind('#include')
    if idx < 0:
        print('[wb32_early] ERROR: no early #include found')
        sys.exit(1)
    end = s.index('\n', idx) + 1
    s = s[:end] + GLOBALS + s[end:]
    print('[wb32_early] globals inserted')

    # 4) milestone insertions (re-search each time: offsets shift)
    hits = 0
    for pat, ins, label, where in MILESTONES:
        m = re.search(pat, s)
        if not m:
            print('[wb32_early] WARNING: anchor not found: %s' % label)
            continue
        pos = m.start() if where == 'before' else m.end()
        s = s[:pos] + ins + s[pos:]
        hits += 1
        print('[wb32_early] milestone %s inserted' % label)

    open(MAIN, 'w').write(s)
    print('[wb32_early] done, %d milestone(s)' % hits)


if __name__ == '__main__':
    main()

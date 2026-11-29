#!/usr/bin/env python3
"""WB32 early-boot mileposts in .data (readable from LK while the kernel is
already dead, no pstore / no linear-map tricks needed).

Why: on 2026-11-29 18:2x the device entered a 2-3s reboot loop.  Every reboot
wiped LK's log ring and LK also re-copies an empty ramoops, so pstore is
useless.  Writes to the reserved DDR window 0x9f000000 are only possible after
paging_init(); the .data array below lives inside the kernel image, which is
mapped from the very first boot page tables, so we can stamp it much earlier.

Physical address = symbol address - 0x40000000 (VA 0xc0008000 -> 0x80008000),
so LK can read it with:
    fastboot oem debug readl <sym - 0x40000000 + 4*i>

Layout (wb32_early[i]):
  [0] = 0xa0 | stage at end of setup_arch()
  [1] = 0xa1 | stage at end of mm_init()
  [2] = 0xa2 | stage at end of sched_init()
  [3] = 0xa3 | stage at rest_init()/arch_call_rest_init()
  [4] = 0xa4 | stage just before kernel_execve("/init")
  [5] = stage at very entry of start_kernel() (may be lost: write is cached,
        but the flush at [0] pushes it out, so it survives if we reach [0])
  [7] = boot counter (incremented at start_kernel entry, survives resets)

Idempotent: re-running does nothing if the marker is present.
Input: path to the mlinux32 kernel tree.
"""
import os
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else 'mlinux32'
MAIN = os.path.join(ROOT, 'init', 'main.c')
MARK = 'WB32_EARLY'

GLOBALS = r'''
/* ---- WB32 early boot mileposts (injected by wb32_early_patch.py) ---- */
#include <asm/barrier.h>
#include <asm/cacheflush.h>

volatile unsigned int wb32_early[8];

static void wb32_em(int i, unsigned int v)
{
	wb32_early[i] = v;
	dsb(sy);
	flush_cache_all();
}
'''

ANCHORS = [
    # (anchor, insertion, label)
    ("\tsetup_arch(&command_line);",
     "\n\twb32_em(0, 0xa0000000U);\t/* WB32_EARLY: setup_arch done */",
     "setup_arch"),
    ("\tmm_init();",
     "\n\twb32_em(1, 0xa1000000U);\t/* WB32_EARLY: mm_init done */",
     "mm_init"),
    ("\tsched_init();",
     "\n\twb32_em(2, 0xa2000000U);\t/* WB32_EARLY: sched_init done */",
     "sched_init"),
    ("\tarch_call_rest_init();",
     "\n\twb32_em(3, 0xa3000000U);\t/* WB32_EARLY: rest_init */",
     "rest_init"),
]

ENTRY_ANCHOR = "asmlinkage __visible void __init __no_sanitize_address start_kernel(void)\n{"
ENTRY_INSERT = ("\n\t/* WB32_EARLY: boot counter + entry stamp */"
                "\n\twb32_early[7] = wb32_early[7] + 1;"
                "\n\twb32_early[5] = 0xa5000000U;\n")

EXEC_ANCHOR = "\treturn kernel_execve(init_filename, argv_init, envp_init);"
EXEC_INSERT = ("\n\twb32_em(4, 0xa4000000U);\t/* WB32_EARLY: about to exec /init */\n")


def main():
    s = open(MAIN).read()
    if MARK in s:
        print('[wb32_early] already injected, nothing to do')
        return

    # 1) globals: insert right after the last #include near the top
    idx = s.rfind('#include')
    if idx < 0:
        print('[wb32_early] ERROR: no #include found')
        sys.exit(1)
    end = s.index('\n', idx) + 1
    s = s[:end] + GLOBALS + s[end:]

    hits = 0
    for anchor, ins, label in ANCHORS:
        if anchor in s:
            s = s.replace(anchor, anchor + ins, 1)
            hits += 1
            print('[wb32_early] milestone %s inserted' % label)
        else:
            print('[wb32_early] WARNING: anchor not found: %s' % label)

    if ENTRY_ANCHOR in s:
        s = s.replace(ENTRY_ANCHOR, ENTRY_ANCHOR + ENTRY_INSERT, 1)
        hits += 1
        print('[wb32_early] entry counter inserted')
    else:
        print('[wb32_early] WARNING: start_kernel anchor not found')

    if EXEC_ANCHOR in s:
        s = s.replace(EXEC_ANCHOR, EXEC_INSERT + EXEC_ANCHOR, 1)
        hits += 1
        print('[wb32_early] exec milestone inserted')
    else:
        print('[wb32_early] WARNING: kernel_execve anchor not found')

    open(MAIN, 'w').write(s)
    print('[wb32_early] done, %d insertion(s)' % hits)


if __name__ == '__main__':
    main()

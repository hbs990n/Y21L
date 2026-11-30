#!/usr/bin/env python3
"""ARM64 早期探针 v9 = v8 全部 + 关 APSS watchdog + initcall 时间戳。

背景：v8 证明内核跑到 do_initcall_level 第 400 多项后硬复位，不走 panic/die，
崩点漂移(280/412/415) => 强烈提示 APSS watchdog 定时复位。
主线内核没有 qcom,msm-watchdog 驱动(32位 watchdog_v2.c 未移植)，无人喂狗。

v9 新增：
  A) head.S primary_entry 最早期(MMU off)用物理地址直接关狗：
       WDT0_EN @ 0xb017008 = 0          (注意不是 0xb017000，那是 base)
       证据: 0x9f000250=关前EN, 0x254=关后EN(应0), 0x258=0x57444447('DDGW'低16=0x4447)
       若关前读到 1 且关后读到 0，且内核不再复位 => 铁证是 APSS watchdog。
  B) main.c do_one_initcall 加 CNTPCT_EL0 时间戳(19.2MHz)：
       0x9f000230/234 = 第一个 initcall 的 t0 (lo/hi)
       0x9f000238/23c = 最近一个 initcall 的 (now-t0) (lo/hi)
       复位后 (0x238/23c)/19.2e6 = 从第一个 initcall 到死的时间(秒)，
       若每次都同一时长 => 定时复位。

探针地址(v8 用 0x000-0x1c0，v9 新增 0x230-0x258，不与 HYP 0x130-0x138 冲突)：
  0x250 关狗前 WDT0_EN   0x254 关狗后 WDT0_EN   0x258 关狗标记 0x4447
  0x230/234 t0 lo/hi     0x238/23c elapsed lo/hi

实现要点同 v8：MMU off 只写物理地址，仅用 x9/x10/x11(primary_entry 全程不碰)。
"""
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'mlinux64'
hp = root + '/arch/arm64/kernel/head.S'
mp = root + '/init/main.c'
h = open(hp).read()
m = open(mp).read()

if 'WB64P' in h:
    print('head.S: WB64P probe already present, skip')
    sys.exit(0)


def phys_mark(tag, imm, addr):
    """MMU off：x9 = 0x9f000000，str w10,[x9,#off]"""
    off = addr & 0xffff
    assert 0x100 <= off <= 0xfff, hex(off)
    return '''\t/* WB64P %s -> 0x%08x */
\tmov\tx9, #0x9f00
\tlsl\tx9, x9, #16
\tmov\tw10, #0x%04x
\tstr\tw10, [x9, #0x%03x]
\tdsb\tsy
''' % (tag, addr, imm, off)


def va_mark(tag, imm, addr):
    """MMU on：x9 = kimage_voffset, x10 = __va(0x9f000000), str w11"""
    off = addr & 0xffff
    return '''\t/* WB64P %s -> 0x%08x (MMU on, via kimage_voffset) */
\tadr_l\tx9, kimage_voffset
\tldr\tx9, [x9]
\tmov\tx10, #0x9f00
\tlsl\tx10, x10, #16
\tadd\tx10, x10, x9
\tmov\tw11, #0x%04x
\tstr\tw11, [x10, #0x%03x]
\tdsb\tsy
''' % (tag, addr, imm, off)


def insert_after_once(src, anchor, text, label):
    n = src.count(anchor)
    if n != 1:
        print('ERROR: %s anchor count = %d (need 1): %r' % (label, n, anchor[:80]))
        sys.exit(1)
    return src.replace(anchor, anchor + '\n' + text, 1)


def insert_before_once(src, anchor, text, label):
    n = src.count(anchor)
    if n != 1:
        print('ERROR: %s anchor count = %d (need 1): %r' % (label, n, anchor[:80]))
        sys.exit(1)
    return src.replace(anchor, text + '\n' + anchor, 1)


# ---- MARK0 ----
a0 = 'SYM_CODE_START(primary_entry)\n'
if h.count(a0) != 1:
    print('ERROR: primary_entry anchor count=%d' % h.count(a0)); sys.exit(1)
if 'WB_MARK0' not in h:
    m0 = '''\t/* WB_MARK0: stext first instruction */
\tmov\tx9, #0x9f00
\tlsl\tx9, x9, #16
\tmov\tw10, #0xa0c0
\tstr\tw10, [x9]
\tdsb\tsy
'''
    h = h.replace(a0, a0 + m0 + phys_mark('A010', 0xa010, 0x9f000108), 1)
else:
    marker = '\tdsb\tsy\n'
    pos = h.find('WB_MARK0')
    if pos < 0:
        print('ERROR: WB_MARK0 text not found'); sys.exit(1)
    end = h.find(marker, pos)
    if end < 0:
        print('ERROR: WB_MARK0 dsb not found'); sys.exit(1)
    end += len(marker)
    h = h[:end] + phys_mark('A010', 0xa010, 0x9f000108) + h[end:]

# ---- v9 新增：关 APSS watchdog（插在 record_mmu_state 之前，即 MARK0/A010 之后）----
# 只用 x9(探针页)/x10(数据)/x11(WDT base)，primary_entry 全程不碰这三个。
# WDT0_EN 在 base+0x08（WDT0_RST=+0x04, WDT0_EN=+0x08, 见 watchdog_v2.c）。
wdt_disable = '''\t/* WB64_WDT v9: disable APSS watchdog @ 0xb017008 (WDT0_EN) */
\tmov\tx9, #0xb017
\tlsl\tx9, x9, #12
\tldr\tw10, [x9, #8]
\tmov\tx11, #0x9f00
\tlsl\tx11, x11, #16
\tstr\tw10, [x11, #0x250]
\tmov\tw10, #0
\tstr\tw10, [x9, #8]
\tdsb\tsy
\tldr\tw10, [x9, #8]
\tstr\tw10, [x11, #0x254]
\tmov\tw10, #0x4447
\tstr\tw10, [x11, #0x258]
\tdsb\tsy
'''
h = insert_before_once(h, '\tbl\trecord_mmu_state\n', wdt_disable, 'WB64_WDT')

# A011: record_mmu_state 返回
h = insert_after_once(h,
    '\tbl\trecord_mmu_state\n',
    phys_mark('A011', 0xa011, 0x9f00010c), 'A011 record_mmu_state')

# A012: preserve_boot_args 返回
h = insert_after_once(h,
    '\tbl\tpreserve_boot_args\n',
    phys_mark('A012', 0xa012, 0x9f000110), 'A012 preserve_boot_args')

# A013: __pi_create_init_idmap 返回
h = insert_after_once(h,
    '\tbl\t__pi_create_init_idmap\n',
    phys_mark('A013', 0xa013, 0x9f000114), 'A013 create_init_idmap')

# A014: init_kernel_el 之前。注意必须插在 "1:" 标签**之后**
a14 = '1:\tmov\tx0, x19\n\tbl\tinit_kernel_el'
if h.count(a14) != 1:
    print('ERROR: A014 anchor count=%d' % h.count(a14)); sys.exit(1)
h = h.replace(a14,
    '1:\n' + phys_mark('A014', 0xa014, 0x9f000118) +
    '\tmov\tx0, x19\n\tbl\tinit_kernel_el', 1)

# A015: init_kernel_el 返回（eret 到 EL1）
a15 = '\tbl\tinit_kernel_el\t\t\t// w0=cpu_boot_mode\n\tmov\tx20, x0\n'
if h.count(a15) != 1:
    print('ERROR: A015 anchor count=%d' % h.count(a15)); sys.exit(1)
h = h.replace(a15,
    '\tbl\tinit_kernel_el\t\t\t// w0=cpu_boot_mode\n' +
    phys_mark('A015', 0xa015, 0x9f00011c) +
    '\tmov\tx20, x0\n', 1)

# A016: __cpu_setup 返回
a16 = '\tbl\t__cpu_setup\t\t\t// initialise processor\n\tb\t__primary_switch\nSYM_CODE_END(primary_entry)'
if h.count(a16) != 1:
    print('ERROR: A016 anchor count=%d' % h.count(a16)); sys.exit(1)
h = h.replace(a16,
    '\tbl\t__cpu_setup\t\t\t// initialise processor\n' +
    phys_mark('A016', 0xa016, 0x9f000120) +
    '\tb\t__primary_switch\nSYM_CODE_END(primary_entry)', 1)

# A017: __primary_switch 入口
a17 = 'SYM_FUNC_START_LOCAL(__primary_switch)\n'
h = insert_after_once(h, a17,
    phys_mark('A017', 0xa017, 0x9f000124), 'A017 primary_switch')

# A018: __enable_mmu 之前
a18 = '\tadrp\tx2, __pi_init_idmap_pg_dir\n\tbl\t__enable_mmu\n'
h = insert_before_once(h, a18,
    phys_mark('A018', 0xa018, 0x9f000128), 'A018 before enable_mmu')

# __enable_mmu 内部三段
a20 = 'SYM_FUNC_START(__enable_mmu)\n'
h = insert_after_once(h, a20,
    phys_mark('A020', 0xa020, 0x9f000148), 'A020 enable_mmu entry')
a21 = '\tphys_to_ttbr x2, x2\n'
h = insert_before_once(h, a21,
    phys_mark('A021', 0xa021, 0x9f00014c), 'A021 granule ok')
a22 = '\tset_sctlr_el1\tx0\n'
h = insert_before_once(h, a22,
    phys_mark('A022', 0xa022, 0x9f000150), 'A022 before set_sctlr_el1')

open(hp, 'w').write(h)
print('head.S: injected WB64_WDT (disable APSS WDT) + A010-A018 + A020-A022 + MARK0')

# ---- main.c ----
if 'et_probe' in m:
    print('main.c: probe already present, skip')
    sys.exit(0)

probe = '''/* ---- early probe (injected by earlyprobe64_v9.py) ---- */
#include <asm/memory.h>
static void __init et_probe(unsigned int v, unsigned long a)
{
\t*(volatile unsigned int *)__va(a) = v;
}
'''
lines = m.split('\n')

idx = None
for i, l in enumerate(lines):
    if 'void start_kernel(void)' in l and ';' not in l:
        idx = i
        break
if idx is None:
    print('ERROR: start_kernel definition not found'); sys.exit(1)
j = idx
while j > 0:
    prev = lines[j - 1].strip()
    if (prev.startswith('__') or 'asmlinkage' in prev or prev.endswith('\\')):
        j -= 1
    else:
        break
lines = lines[:j] + probe.split('\n') + lines[j:]

def inject_after(tag, imm, addr, anchor, label):
    global lines
    n = sum(1 for l in lines if l.strip() == anchor)
    if n != 1:
        print('ERROR: %s anchor count=%d (need 1): %r' % (label, n, anchor)); sys.exit(1)
    for i, l in enumerate(lines):
        if l.strip() == anchor:
            ind = l[:len(l) - len(l.lstrip())]
            lines = lines[:i+1] + [ind + 'et_probe(0x%04x, 0x%08xUL);' % (imm, addr)] + lines[i+1:]
            return

inject_after('A002', 0xa002, 0x9f000104, 'setup_arch(&command_line);', 'A002 setup_arch')
inject_after('A030', 0xa030, 0x9f000160, 'parse_early_param();', 'A030 parse_early_param')
inject_after('A031', 0xa031, 0x9f000164, 'mm_core_init();', 'A031 mm_core_init')
inject_after('A032', 0xa032, 0x9f000168, 'sched_init();', 'A032 sched_init')
inject_after('A033', 0xa033, 0x9f00016c, 'init_IRQ();', 'A033 init_IRQ')
inject_after('A034', 0xa034, 0x9f000170, 'time_init();', 'A034 time_init')
inject_after('A035', 0xa035, 0x9f000174, 'console_init();', 'A035 console_init')
n = sum(1 for l in lines if l.strip() == 'local_irq_enable();')
if n != 2:
    print('ERROR: local_irq_enable count=%d expect 2' % n); sys.exit(1)
for i, l in enumerate(lines):
    if l.strip() == 'local_irq_enable();':
        ind = l[:len(l) - len(l.lstrip())]
        lines = lines[:i+1] + [ind + 'et_probe(0xa036, 0x9f000178UL);'] + lines[i+1:]
        break
inject_after('A037', 0xa037, 0x9f00017c, 'rest_init();', 'A037 before rest_init')
inject_after('A038', 0xa038, 0x9f000180, 'do_pre_smp_initcalls();', 'A038 pre_smp_initcalls')
inject_after('A039', 0xa039, 0x9f000184, 'smp_init();', 'A039 smp_init')
inject_after('A03a', 0xa03a, 0x9f000188, 'do_basic_setup();', 'A03a basic_setup done')
inject_after('A03b', 0xa03b, 0x9f00018c, 'wait_for_initramfs();', 'A03b wait_for_initramfs')
inject_after('A03c', 0xa03c, 0x9f000190, 'do_initcall_level(level, command_line);', 'A03c initcall level')

# v6 + v9 时间戳
probe2 = '''static u64 wb64_t0;
static inline u64 wb64_now(void)
{
\tu64 v;
\tasm volatile("isb; mrs %0, cntpct_el0" : "=r"(v));
\treturn v;
}
static unsigned int wb64_ic_seq;
static void __init wb64_ic_probe(initcall_t fn)
{
\tu64 now = wb64_now();
\tu64 dt;
\twb64_ic_seq++;
\tif (wb64_ic_seq == 1) {
\t\twb64_t0 = now;
\t\t*(volatile unsigned int *)__va(0x9f000230UL) = (unsigned int)now;
\t\t*(volatile unsigned int *)__va(0x9f000234UL) = (unsigned int)(now >> 32);
\t}
\tdt = now - wb64_t0;
\t*(volatile unsigned int *)__va(0x9f000238UL) = (unsigned int)dt;
\t*(volatile unsigned int *)__va(0x9f00023cUL) = (unsigned int)(dt >> 32);
\t*(volatile unsigned int *)__va(0x9f0001a0UL) = (unsigned int)(unsigned long)fn;
\t*(volatile unsigned int *)__va(0x9f0001a4UL) = (unsigned int)(((unsigned long)fn) >> 32);
\t*(volatile unsigned int *)__va(0x9f0001a8UL) = wb64_ic_seq;
}
'''
found_et = False
for i,l in enumerate(lines):
    if l.strip()=='*(volatile unsigned int *)__va(a) = v;':
        lines = lines[:i+2] + probe2.split('\n') + lines[i+2:]
        found_et = True
        break
if not found_et:
    print('ERROR: et_probe func not found'); sys.exit(1)
n = sum(1 for l in lines if l.strip()=='ret = fn();')
if n != 1:
    print('ERROR: ret=fn count=%d'%n); sys.exit(1)
for i,l in enumerate(lines):
    if l.strip()=='ret = fn();':
        ind=l[:len(l)-len(l.lstrip())]
        lines = lines[:i] + [ind+'wb64_ic_probe(fn);'] + lines[i:]
        break

open(mp, 'w').write('\n'.join(lines))
print('main.c: injected A002 + A030-A03c (14 C probes) + wb64_ic_probe(fn/seq + CNTPCT timestamps)')

# ---- v7/v8 panic.c hook ----
pp = root + '/kernel/panic.c'
pv = open(pp).read()
if 'WB64_PANIC' in pv:
    print('panic.c: already patched, skip')
else:
    anchor = '\tlen = vscnprintf(buf, sizeof(buf), fmt, args);\n'
    n = pv.count(anchor)
    if n != 1:
        print('ERROR: vpanic anchor count=%d'%n); sys.exit(1)
    inj = '''/* WB64_PANIC: dump panic text to DDR 0x9f000200 */
\t{
\t\tvolatile unsigned int *dst = (volatile unsigned int *)__va(0x9f000200UL);
\t\tconst unsigned char *src = (const unsigned char *)buf;
\t\tint k;
\t\t*dst++ = 0x50574b42;\t/* 'BKWB' marker */
\t\tfor (k = 0; k < 56; k++) {
\t\t\tunsigned int w = 0;
\t\t\tint b;
\t\t\tfor (b = 0; b < 4; b++)
\t\t\t\tw |= ((unsigned int)src[k * 4 + b]) << (b * 8);
\t\t\t*dst++ = w;
\t\t}
\t}
'''
    if '#include <asm/memory.h>' not in pv:
        pv = pv.replace('#include <asm/sections.h>', '#include <asm/sections.h>\n#include <asm/memory.h>', 1)
    pv = pv.replace(anchor, anchor + inj, 1)
    vp_entry = '\tbool _crash_kexec_post_notifiers = crash_kexec_post_notifiers;\n'
    if pv.count(vp_entry) != 1:
        print('ERROR: vpanic decl anchor count=%d'%pv.count(vp_entry)); sys.exit(1)
    pv = pv.replace(vp_entry, vp_entry +
        '\n\t*(volatile unsigned int *)__va(0x9f0001b0UL) = 0x50414e50;\t/* PANP */\n', 1)
    open(pp, 'w').write(pv)
    print('panic.c: WB64_PANIC text -> 0x9f000200, PANP marker -> 0x9f0001b0')

# ---- v8 die() hook ----
tp = root + '/arch/arm64/kernel/traps.c'
tv = open(tp).read()
if 'WB64_DIE' in tv:
    print('traps.c: already patched, skip')
else:
    die_anchor = '\tint ret;\n\tunsigned long flags;\n\n\traw_spin_lock_irqsave(&die_lock, flags);\n'
    if tv.count(die_anchor) != 1:
        print('ERROR: die() anchor count=%d'%tv.count(die_anchor)); sys.exit(1)
    die_inj = (
        '\tint ret;\n\tunsigned long flags;\n\n'
        '\t/* WB64_DIE */\n'
        '\t*(volatile unsigned int *)__va(0x9f0001b4UL) = 0x44494521;\n'
        '\tif (regs) {\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001b8UL) = (unsigned int)regs->pc;\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001bcUL) = (unsigned int)regs->pstate;\n'
        '\t}\n'
        '\t*(volatile unsigned int *)__va(0x9f0001c0UL) = (unsigned int)err;\n\n'
        '\traw_spin_lock_irqsave(&die_lock, flags);\n'
    )
    tv = tv.replace(die_anchor, die_inj, 1)
    if '#include <asm/memory.h>' not in tv:
        if '#include <asm/atomic.h>' in tv:
            tv = tv.replace('#include <asm/atomic.h>', '#include <asm/memory.h>\n#include <asm/atomic.h>', 1)
        else:
            print('ERROR: no include anchor in traps.c'); sys.exit(1)
    if '#include <asm/memory.h>' not in tv:
        print('ERROR: cannot add memory.h to traps.c'); sys.exit(1)
    open(tp, 'w').write(tv)
    print('traps.c: WB64_DIE -> 0x9f0001b4 (die entry, pc/pstate/err)')

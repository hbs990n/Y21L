#!/usr/bin/env python3
"""ARM64 内核早期细粒度探针 v2（stext -> start_kernel 全链路打点）。

背景：qhypstub v7 finish 探针已证明 32->64 EL2 切换链走通，内核第一条指令
（MARK0 @ 0x9f000000 = 0xa0c0）已执行，但 start_kernel (0xa001) 未到。
需要在 head.S 早期汇编路径上密集打点，定位卡死在哪一步。

探针地址分配（全部在 LK `oem debug readl` 可读的 0x9f000000 窗口）：
  0x9f000000 = 0xa0c0  primary_entry 第一条指令（MARK0，原有）
  0x9f000108 = 0xa010  primary_entry 入口后
  0x9f00010c = 0xa011  record_mmu_state 返回后
  0x9f000110 = 0xa012  preserve_boot_args 返回后
  0x9f000114 = 0xa013  __pi_create_init_idmap 返回后
  0x9f000118 = 0xa014  init_kernel_el 之前（此刻仍在 EL2）
  0x9f00011c = 0xa015  init_kernel_el 返回后（eret 到 EL1）
  0x9f000120 = 0xa016  __cpu_setup 返回后
  0x9f000124 = 0xa017  __primary_switch 入口
  0x9f000128 = 0xa018  __enable_mmu 之前（MMU off 最后一次打点）
  0x9f000140 = 0xa019  __primary_switched 中 bl start_kernel 之前（MMU on）
  0x9f000100 = (v4 移除: start_kernel 开头线性映射未建立，写会 abort)
  0x9f000104 = 0xa002  setup_arch 返回后（main.c）

**禁用地址**：0x9f000130 / 0x134 / 0x138 固定给 HYP(qhypstub) 日志，内核绝不碰。

实现要点：
  - MMU off 阶段直接写物理地址，仅用 x9/x10（primary_entry 全程不碰这两个寄存器）。
  - MMU on 阶段（仅 A019）用 kimage_voffset 把物理地址转成虚拟地址，
    仅用 x9/x10/x11（__primary_switched 到 bl start_kernel 之间不碰）。
  - 所有写后 dsb sy 保证提交到 DDR，LK 侧能读到。
  - 每个锚点做唯一性校验，避免误插到 secondary CPU 路径或注释里。
  - 幂等：检测到 WB64P 标记就跳过整个补丁。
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


# ---- MARK0（保留原有语义，独立注入，避免依赖 earlyprobe.py）----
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
    # earlyprobe.py 已注入 MARK0：紧随其后补 A010
    marker = '\tdsb\tsy\n'
    pos = h.find('WB_MARK0')
    if pos < 0:
        print('ERROR: WB_MARK0 text not found'); sys.exit(1)
    end = h.find(marker, pos)
    if end < 0:
        print('ERROR: WB_MARK0 dsb not found'); sys.exit(1)
    end += len(marker)
    h = h[:end] + phys_mark('A010', 0xa010, 0x9f000108) + h[end:]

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

# A014: init_kernel_el 之前。注意必须插在 "1:" 标签**之后**：
# 前面有 `b 1f` 分支，若插在标签前会被跳过，造成 A014 假阴性。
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

# A016: primary_entry 内 __cpu_setup 返回（用 SYM_CODE_END(primary_entry) 限定唯一）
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

# A018: __enable_mmu 之前（限定在 __primary_switch 之后的第一处）
a18 = '\tadrp\tx2, __pi_init_idmap_pg_dir\n\tbl\t__enable_mmu\n'
h = insert_before_once(h, a18,
    phys_mark('A018', 0xa018, 0x9f000128), 'A018 before enable_mmu')

# ---------- v3 新增：__enable_mmu 内部三段（MMU 仍未开，直写物理地址安全）----------
# A020 = __enable_mmu 入口（granule 检查前）
a20 = 'SYM_FUNC_START(__enable_mmu)\n'
h = insert_after_once(h, a20,
    phys_mark('A020', 0xa020, 0x9f000148), 'A020 enable_mmu entry')
# A021 = granule 检查通过后，phys_to_ttbr 之前
# 若 A020 有而 A021 无 => 卡在 TGRAN 检查 / __no_granule_support 死循环
a21 = '\tphys_to_ttbr x2, x2\n'
h = insert_before_once(h, a21,
    phys_mark('A021', 0xa021, 0x9f00014c), 'A021 granule ok')
# A022 = set_sctlr_el1 之前（TTBR0/TTBR1 已装载）
# 若 A021 有而 A022 无 => 卡在 load_ttbr1/x3 granule 分支
a22 = '\tset_sctlr_el1\tx0\n'
h = insert_before_once(h, a22,
    phys_mark('A022', 0xa022, 0x9f000150), 'A022 before set_sctlr_el1')
# 注意：不能在 set_sctlr_el1 之后直写物理地址——MMU 开启后 0x9f000000
# 不在 idmap/direct map 中，直写会 Data Abort。所以最后的可读点是 A022。

# v4: 去掉 A019。原因：__primary_switched 在 MMU 开启后、setup_arch/paging_init
# 建立线性映射之前运行，此时 __va(0x9f000140) 未被映射，写它会 Data Abort，
# 探针自身会把内核打崩——之前 A019 读不到是探针 bug，不是内核卡点。

open(hp, 'w').write(h)
print('head.S: injected A010-A018 + A020-A022 (12 marks, MMU-off only) + MARK0')

# ---- main.c: start_kernel 后半段 + initcall 阶段（v5 新增）----
# 关键前提：A002 已证明 setup_arch 跑过 => linear map 已建立，__va() 合法。
# 这些探针全在 setup_arch 之后，用 et_probe(C 层) 写 0x9f0001xx 安全。
# 地址避开 HYP 通道 0x130/134/138，也避开 head.S 已用的 0x100-0x150。
if 'et_probe' in m:
    print('main.c: probe already present, skip')
    sys.exit(0)

probe = '''/* ---- early probe (injected by earlyprobe64_v5.py) ---- */
#include <asm/memory.h>
static void __init et_probe(unsigned int v, unsigned long a)
{
	*(volatile unsigned int *)__va(a) = v;
}
'''
lines = m.split('\n')

# 在 start_kernel 定义前插入 probe 函数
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
    """在唯一锚点行后插入 et_probe"""
    global lines
    n = sum(1 for l in lines if l.strip() == anchor)
    if n != 1:
        print('ERROR: %s anchor count=%d (need 1): %r' % (label, n, anchor)); sys.exit(1)
    for i, l in enumerate(lines):
        if l.strip() == anchor:
            ind = l[:len(l) - len(l.lstrip())]
            lines = lines[:i+1] + [ind + 'et_probe(0x%04x, 0x%08xUL);' % (imm, addr)] + lines[i+1:]
            return

# setup_arch 后（原来 A002）
inject_after('A002', 0xa002, 0x9f000104, 'setup_arch(&command_line);', 'A002 setup_arch')

# start_kernel 后半段（线性映射已建，全部安全）
inject_after('A030', 0xa030, 0x9f000160, 'parse_early_param();', 'A030 parse_early_param')
inject_after('A031', 0xa031, 0x9f000164, 'mm_core_init();', 'A031 mm_core_init')
inject_after('A032', 0xa032, 0x9f000168, 'sched_init();', 'A032 sched_init')
inject_after('A033', 0xa033, 0x9f00016c, 'init_IRQ();', 'A033 init_IRQ')
inject_after('A034', 0xa034, 0x9f000170, 'time_init();', 'A034 time_init')
inject_after('A035', 0xa035, 0x9f000174, 'console_init();', 'A035 console_init')
# local_irq_enable 有两处：用带 "early_boot_irqs_disabled = false;" 前缀的复合锚点定位第一处
n = sum(1 for l in lines if l.strip() == 'local_irq_enable();')
if n != 2:
    print('ERROR: local_irq_enable count=%d expect 2' % n); sys.exit(1)
for i, l in enumerate(lines):
    if l.strip() == 'local_irq_enable();':
        ind = l[:len(l) - len(l.lstrip())]
        lines = lines[:i+1] + [ind + 'et_probe(0xa036, 0x9f000178UL);'] + lines[i+1:]
        break   # 只插第一处（start_kernel 内）
inject_after('A037', 0xa037, 0x9f00017c, 'rest_init();', 'A037 before rest_init')

# kernel_init / kernel_init_freeable（init 线程，setup_arch 之后必然 linear map 已建）
inject_after('A038', 0xa038, 0x9f000180, 'do_pre_smp_initcalls();', 'A038 pre_smp_initcalls')
inject_after('A039', 0xa039, 0x9f000184, 'smp_init();', 'A039 smp_init')
inject_after('A03a', 0xa03a, 0x9f000188, 'do_basic_setup();', 'A03a basic_setup done')
inject_after('A03b', 0xa03b, 0x9f00018c, 'wait_for_initramfs();', 'A03b wait_for_initramfs')

# do_initcalls 内：每次 do_initcall_level 前打点（level 0..N），记录最后进入的 level
# 锚点 'do_initcall_level(level, command_line);' 在 do_initcalls 内唯一
inject_after('A03c', 0xa03c, 0x9f000190, 'do_initcall_level(level, command_line);', 'A03c initcall level')

# ---- v6 新增：记录正在执行的 initcall 函数地址 ----
# 关键：在 do_one_initcall() 里 ret = fn() 之前写 fn 地址低32位。
# panic 后重启循环，DDR 值不丢，最后留下的 fn 就是崩溃的 initcall。
# 地址 0x9f0001a0 = fn 低32位；0x9f0001a4 = fn 高32位（通常 0xffffffc0 之类）；
# 0x9f0001a8 = initcall 序号（用静态计数器）。
probe2 = '''static unsigned int wb64_ic_seq;
static void __init wb64_ic_probe(initcall_t fn)
{
	wb64_ic_seq++;
	*(volatile unsigned int *)__va(0x9f0001a0UL) = (unsigned int)(unsigned long)fn;
	*(volatile unsigned int *)__va(0x9f0001a4UL) = (unsigned int)(((unsigned long)fn) >> 32);
	*(volatile unsigned int *)__va(0x9f0001a8UL) = wb64_ic_seq;
}
'''
# 把 probe2 函数插到 et_probe 函数之后（同一个 probe 块里）
found_et = False
for i,l in enumerate(lines):
    if l.strip()=='*(volatile unsigned int *)__va(a) = v;':
        # et_probe 函数体：赋值行的下一行是闭合大括号，再往后插 probe2
        lines = lines[:i+2] + probe2.split('\n') + lines[i+2:]
        found_et = True
        break
if not found_et:
    print('ERROR: et_probe func not found'); sys.exit(1)
# 在 ret = fn(); 之前插入调用
n = sum(1 for l in lines if l.strip()=='ret = fn();')
if n != 1:
    print('ERROR: ret=fn count=%d'%n); sys.exit(1)
for i,l in enumerate(lines):
    if l.strip()=='ret = fn();':
        ind=l[:len(l)-len(l.lstrip())]
        lines = lines[:i] + [ind+'wb64_ic_probe(fn);'] + lines[i:]
        break

open(mp, 'w').write('\n'.join(lines))
print('main.c: injected A002 + A030-A03c (14 C probes) + wb64_ic_probe (initcall fn addr/seq)')

# ---- v7 新增：hook vpanic()，把 panic 文本拷到 DDR 0x9f0001c0 (64B) ----
# 这样 LK 侧 oem debug readl 0x9f0001c0..0x1fc 直接读出 ASCII，
# 无需串口就能看到确切 panic 原因。
pp = root + '/kernel/panic.c'
pv = open(pp).read()
if 'WB64_PANIC' in pv:
    print('panic.c: already patched, skip')
else:
    anchor = '\tlen = vscnprintf(buf, sizeof(buf), fmt, args);\n'
    n = pv.count(anchor)
    if n != 1:
        print('ERROR: vpanic anchor count=%d'%n); sys.exit(1)
    inj = '''/* WB64_PANIC: dump panic text to DDR 0x9f0001c0 */
	{
		volatile unsigned int *dst = (volatile unsigned int *)__va(0x9f000200UL);
		const unsigned char *src = (const unsigned char *)buf;
		int k;
		*dst++ = 0x50574b42;	/* 'BKWB' marker */
		for (k = 0; k < 56; k++) {
			unsigned int w = 0;
			int b;
			for (b = 0; b < 4; b++)
				w |= ((unsigned int)src[k * 4 + b]) << (b * 8);
			*dst++ = w;
		}
	}
'''
    # panic.c 需要 __va：加 #include <asm/memory.h>
    if '#include <asm/memory.h>' not in pv:
        pv = pv.replace('#include <asm/sections.h>', '#include <asm/sections.h>\n#include <asm/memory.h>', 1)
    pv = pv.replace(anchor, anchor + inj, 1)
    # v8: vpanic 入口第一行打 marker 'PANP' -> 0x9f0001b0，确认是否进入 panic 路径
    vp_entry = '\tbool _crash_kexec_post_notifiers = crash_kexec_post_notifiers;\n'
    if pv.count(vp_entry) != 1:
        print('ERROR: vpanic decl anchor count=%d'%pv.count(vp_entry)); sys.exit(1)
    pv = pv.replace(vp_entry, vp_entry +
        '\n\t*(volatile unsigned int *)__va(0x9f0001b0UL) = 0x50414e50;\t/* PANP */\n', 1)
    open(pp, 'w').write(pv)
    print('panic.c: WB64_PANIC text -> 0x9f000200, PANP marker -> 0x9f0001b0')

# ---- v8: hook arm64 die() 记录 oops 现场 ----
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

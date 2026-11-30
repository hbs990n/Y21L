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

# ---- main.c: start_kernel / setup_arch（沿用早期逻辑，但独立实现）----
if 'et_probe' in m:
    print('main.c: probe already present, skip')
    sys.exit(0)

probe = '''/* ---- early probe (injected by earlyprobe64_v2.py) ---- */
#include <asm/memory.h>
static void __init et_probe(unsigned int v, unsigned long a)
{
	*(volatile unsigned int *)__va(a) = v;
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
# 向上跨过 __visible/__noreturn 等属性行，把 probe 放到属性行之前
j = idx
while j > 0:
    prev = lines[j - 1].strip()
    if (prev.startswith('__') or 'asmlinkage' in prev or prev.endswith('\\')):
        j -= 1
    else:
        break
lines = lines[:j] + probe.split('\n') + lines[j:]

# 重新定位 start_kernel 的左大括号
idx = None
for i, l in enumerate(lines):
    if 'void start_kernel(void)' in l and ';' not in l:
        idx = i
        break
k = None
for i in range(idx, min(idx + 6, len(lines))):
    if lines[i].strip() == '{':
        k = i
        break
if k is None:
    print('ERROR: start_kernel opening brace not found'); sys.exit(1)
# 放在局部变量声明之后，避免 C89 混合声明/语句告警（GNU C 虽允许，但保守处理）
ins = k + 1
while ins < len(lines) and lines[ins].strip().startswith(('char ', 'unsigned ', 'int ')):
    ins += 1
# v4: 不在 start_kernel 开头写探针——paging_init 尚未建立线性映射，
# __va(0x9f000100) 未映射会 Data Abort。只在 setup_arch 之后打 A002。
# （et_probe 函数定义保留，A002 用得到）

out = []
for l in lines:
    out.append(l)
    if 'setup_arch(&command_line);' in l:
        out.append('\tet_probe(0xa002, 0x9f000104UL);')
open(mp, 'w').write('\n'.join(out))
print('main.c: MARK1(0xa001) + MARK2(0xa002) injected')

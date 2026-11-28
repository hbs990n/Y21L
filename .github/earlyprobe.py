#!/usr/bin/env python3
"""早期探针：三级打点，判断内核死在哪一段。

级别与地址（读法：lk2nd 里 `oem debug readl <addr>`）：
  0x9f000000 = 0x0000A0C0  -> 内核第一条指令(stext)执行了      【head.S 注入】
  0x9f000100 = 0x0000A001  -> 进了 start_kernel()             【main.c 注入】
  0x9f000104 = 0x0000A002  -> setup_arch 之后
另外 start_kernel 会尝试把 fb(0x83200000) 涂绿。

选择 0x9fxxxxxx 的理由：实测该区域全是 DDR 训练 pattern（0x2aa28aa2 族），
从未被任何代码写过，且远离 ramoops(0x9ff8_0000) 与内核镜像(0x8020_0000)。
（0x9ff00000 不能用：被 lk2nd 的 ramoops 初始化覆盖。）

注意 start_kernel 定义是跨行的：
    asmlinkage __visible __init __no_sanitize_address __noreturn __no_stack_protector
    void start_kernel(void)
    {
插在 "void start_kernel(void)" 之前会让上面那行属性（含 __noreturn）粘到探针函数上，
导致 start_kernel 后续代码被当作不可达整体删除。必须插在属性行之前。
"""
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'mlinux'

MARK0 = 0x9f000000   # stext
MARK1 = 0x9f000100   # start_kernel
MARK2 = 0x9f000104   # setup_arch 返回后

# ---------- 1) head.S: 内核第一条指令 ----------
hp = root + '/arch/arm64/kernel/head.S'
h = open(hp).read()
if 'WB_MARK0' not in h:
    asm = '''
	/* WB_MARK0: 内核第一条指令标记（MMU off，直接写物理地址） */
	mov	x9, #0x9f00
	lsl	x9, x9, #16
	mov	w10, #0xa0c0
	str	w10, [x9]
	dsb	sy
'''
    import re
    m = re.search(r'\n(SYM_CODE_START\((?:primary_entry|stext)\)\n|ENTRY\((?:primary_entry|stext)\)\n)', h)
    if m:
        h = h[:m.end()] + asm + h[m.end():]
        open(hp, 'w').write(h)
        print('head.S: MARK0 injected at %s' % m.group(1).strip())
    else:
        print('WARN: stext entry not found, skip head.S')

# ---------- 2) main.c: start_kernel + setup_arch ----------
p = root + '/init/main.c'
s = open(p).read()
if 'et_probe' in s:
    print('main.c: probe already present')
else:
    probe = '''
/* ---- early probe (injected by earlyprobe.py) ---- */
#include <asm/memory.h>
static void et_probe(unsigned int v, unsigned long a)
{
	*(volatile unsigned int *)__va(a) = v;
}
static void et_screen_green(void)
{
	volatile unsigned int *fb = (volatile unsigned int *)__va(0x83200000UL);
	int i;
	for (i = 0; i < 480 * 854; i++)
		fb[i] = 0x0000ff00;	/* xrgb8888 纯绿 */
}
'''
    lines = s.split('\n')
    idx = None
    for i, l in enumerate(lines):
        if 'start_kernel(void)' in l and ';' not in l:
            idx = i
            break
    if idx is None:
        print('ERROR: start_kernel definition not found')
        sys.exit(1)
    j = idx
    while j > 0:
        prev = lines[j - 1].strip()
        if prev.startswith('__') or 'asmlinkage' in prev or prev.endswith('\\'):
            j -= 1
        else:
            break
    lines = lines[:j] + probe.split('\n') + lines[j:]

    idx = None
    for i, l in enumerate(lines):
        if 'start_kernel(void)' in l and ';' not in l:
            idx = i
            break
    k = None
    for i in range(idx, min(idx + 5, len(lines))):
        if lines[i].strip() == '{':
            k = i
            break
    if k is None:
        print('ERROR: opening brace not found')
        sys.exit(1)
    lines = lines[:k + 1] + [
        '\tet_probe(0x%08x, 0x%08xUL);' % (0xA001, MARK1),
        '\tet_screen_green();',
    ] + lines[k + 1:]

    # setup_arch 之后打点：在 setup_arch 调用之后插入
    out = []
    for l in lines:
        out.append(l)
        if 'setup_arch(&command_line);' in l:
            out.append('\tet_probe(0x%08x, 0x%08xUL);' % (0xA002, MARK2))
    open(p, 'w').write('\n'.join(out))
    print('main.c: MARK1 + screen + MARK2 injected')

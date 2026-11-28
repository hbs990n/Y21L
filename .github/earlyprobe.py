#!/usr/bin/env python3
"""在 start_kernel 入口注入早期探针：把 MDP framebuffer 涂绿 + 写内存标记。

用途：内核若在 C 代码之前就挂，屏幕不会有任何变化；只要能进入 start_kernel，
整屏立刻变绿（依赖 lk2nd 的 MDP autorefresh，不需要任何内核驱动）。
另外把 0xE7A10001 写到 0x9ff00000，lk2nd 可用 `oem debug readl` 读回。

注意：start_kernel 的定义是跨行的——
    asmlinkage __visible __init __no_sanitize_address __noreturn __no_stack_protector
    void start_kernel(void)
    {
如果插在 "void start_kernel(void)" 之前，上面那行属性（含 __noreturn）会粘到
探针函数上，导致 start_kernel 后续代码被当作不可达整体删除，内核进 C 就崩。
因此必须插在属性行之前。
"""
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'mlinux'
p = root + '/init/main.c'
s = open(p).read()

if 'et_probe' in s:
    print('probe already present')
    sys.exit(0)

probe = '''
/* ---- early probe (injected by earlyprobe.py) ---- */
#include <asm/memory.h>
static void et_probe(unsigned int v)
{
	volatile unsigned int *fb = (volatile unsigned int *)__va(0x83200000UL);
	int i;
	for (i = 0; i < 480 * 854; i++)
		fb[i] = 0x0000ff00;	/* xrgb8888 纯绿 */
	*(volatile unsigned int *)__va(0x9ff00000UL) = v;
}
'''

lines = s.split('\n')

# 1) 找到 start_kernel 的定义行（排除声明行，声明带分号）
idx = None
for i, l in enumerate(lines):
    if 'start_kernel(void)' in l and ';' not in l:
        idx = i
        break
if idx is None:
    print('ERROR: start_kernel definition not found')
    sys.exit(1)

# 2) 向上回溯属性行 / 返回类型说明行
j = idx
while j > 0:
    prev = lines[j - 1].strip()
    if prev.startswith('__') or 'asmlinkage' in prev or prev.endswith('\\'):
        j -= 1
    else:
        break
print('attr lines %d..%d: %r' % (j, idx - 1, lines[j:idx]))

# 3) 在属性行之前插入探针定义
lines = lines[:j] + probe.split('\n') + lines[j:]

# 4) 重新定位函数体开括号，插入调用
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
    print('ERROR: opening brace of start_kernel not found')
    sys.exit(1)

lines = lines[:k + 1] + ['\tet_probe(0xE7A10001);'] + lines[k + 1:]

open(p, 'w').write('\n'.join(lines))
print('probe injected at line %d (call at %d)' % (j, k + 1))

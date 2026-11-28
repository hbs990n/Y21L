#!/usr/bin/env python3
"""在 start_kernel 入口注入早期探针：把 MDP framebuffer 涂绿 + 写内存标记。

用途：内核若在 C 代码之前就挂，屏幕不会有任何变化；只要能进入 start_kernel，
整屏立刻变绿（依赖 lk2nd 的 MDP autorefresh，不需要任何内核驱动）。
另外把 0xE7A10001 写到 0x9ff00000，lk2nd 可用 `oem debug readl` 读回。
"""
import re
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'mlinux'
p = root + '/init/main.c'
s = open(p).read()

if 'et_probe' in s:
    print('probe already present')
    sys.exit(0)

probe = r'''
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

pat = re.compile(r'\n(asmlinkage __visible void __init [^\n]*start_kernel\(void\)\n\{)')
m = pat.search(s)
if not m:
    pat2 = re.compile(r'\n([^\n]*\bstart_kernel\(void\)\n\{)')
    m = pat2.search(s)
if not m:
    print('ERROR: start_kernel definition not found')
    print('--- 可能的定义行 ---')
    for line in s.splitlines():
        if 'start_kernel' in line:
            print(repr(line))
    sys.exit(1)

s = s[:m.start()] + '\n' + probe + m.group(1) + '\n\tet_probe(0xE7A10001);' + s[m.end():]
open(p, 'w').write(s)
print('probe injected into init/main.c')

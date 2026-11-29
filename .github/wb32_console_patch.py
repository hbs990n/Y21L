#!/usr/bin/env python3
"""WB32 DDR console.

复位发生在 exec /init 之后 ~100ms，klog kthread 连第一轮都跑不到，kmsg_dump
路线不可靠。这里直接注册一个 struct console，printk 每出来一行就往保留窗口
里抄一份（带 cache flush），完全绕开线程、pstore、块设备。

缓冲：0x9f010000 .. 0x9f017fff（32KB）
  [0] = magic 'WBCL' (0x4c434257)
  [1] = 已写字节数（head，用于判断最后写到哪）
  [2] = 回绕次数
  [16..] = 文本（环形）
"""
import os
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else 'mlinux32'
MAIN = os.path.join(ROOT, 'init', 'main.c')
MARK = 'wb32_cl_write'

CODE = r'''
/* ---- WB32 DDR console (injected by wb32_console_patch.py) ---- */
#include <linux/console.h>
#include <asm/io.h>
#include <asm/barrier.h>
#include <asm/cacheflush.h>

static unsigned int wb32_cl_head;

static void wb32_cl_write(struct console *co, const char *s, unsigned int n)
{
	unsigned char *d = (unsigned char *)__va(0x9f010000UL);
	unsigned int i, h = wb32_cl_head;
	unsigned int wrap = ((u32 *)d)[2];

	if (h + n >= 0x7ff0) {
		h = 0;
		wrap++;
	}
	if (n > 0x7000) {
		s += n - 0x7000;
		n = 0x7000;
	}
	for (i = 0; i < n; i++)
		d[16 + h + i] = (unsigned char)s[i];
	wb32_cl_head = h + n;
	((u32 *)d)[0] = 0x4c434257U;
	((u32 *)d)[1] = wb32_cl_head;
	((u32 *)d)[2] = wrap;
	dsb(sy);
	dmac_flush_range(d + 16 + h, d + 16 + h + n);
	dmac_flush_range(d, d + 16);
}

static struct console wb32_cl = {
	.name	= "wb32cl",
	.write	= wb32_cl_write,
	.flags	= CON_PRINTBUFFER,
	.index	= -1,
};

static int __init wb32_cl_init(void)
{
	register_console(&wb32_cl);
	return 0;
}
late_initcall(wb32_cl_init);
/* ---- end WB32 DDR console ---- */
'''


def main():
    s = open(MAIN).read()
    if MARK in s:
        print('[wb32_console] already injected')
        return
    s = s.rstrip() + '\n\n' + CODE
    open(MAIN, 'w').write(s)
    print('[wb32_console] injected DDR console into %s' % MAIN)


if __name__ == '__main__':
    main()

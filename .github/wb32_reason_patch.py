#!/usr/bin/env python3
"""WB32 reset-reason recorder.

设备现在 2~3 秒复位一次：klog 线程来不及跑第一轮（复位发生在 exec /init 后
约 100~200ms），pstore console 只有 0x52 字节。所以改成**在复位路径本身里
直接写 DDR**，复位后 LK 用 readl 就能读出「谁发起的复位」。

写入位置（都在 256KB 的 wb32-diag 保留窗口内，不碰 probe.log/unbound 区）：
  0x9f000c80 = 最后触发的 reason id（0xb0000000|id）
  0x9f000c84 = 触发时的 jiffies
  0x9f000c88 = 触发次数
  0x9f000cc0..0x9f000cdf = 触发函数带的字符串（cmd / panic fmt）
  0x9f000df8 = deferred probe 轮次
  0x9f000e00 + 32*(n&7) = 最近 8 个被 deferred probe 的设备名

id 表：
  1 kernel_restart   2 kernel_power_off   3 emergency_restart
  4 orderly_reboot   5 orderly_poweroff   6 panic
  7 thermal critical 8 thermal shutdown   9 thermal reboot
"""
import os
import re
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else 'mlinux32'
MARK = 'WB32_REASON'

HELPERS = r'''
/* ---- WB32_REASON: 复位原因记录器（复位后 DDR 仍可读） ---- */
#include <asm/io.h>
#include <asm/barrier.h>
#include <asm/cacheflush.h>
#include <linux/jiffies.h>
#include <linux/kmsg_dump.h>
#include <linux/slab.h>

static void wb32_rr(unsigned int id, const char *s)
{
	unsigned char *d = (unsigned char *)__va(0x9f000c80UL);
	unsigned int i;

	((u32 *)d)[0] = 0xb0000000U | (id & 0xff);
	((u32 *)d)[1] = (u32)jiffies;
	((u32 *)d)[2] = ((u32 *)d)[2] + 1;
	if (s) {
		for (i = 0; i < 30 && s[i]; i++)
			d[0x40 + i] = (unsigned char)s[i];
		d[0x40 + i] = 0;
	}
	dsb(sy);
	flush_cache_all();
}

/* 把 dmesg 尾部 24KB 直接灌进 DDR（复位后仍可读） */
#define WB32_LB_SZ (24 * 1024)

static void wb32_dumpdmesg(unsigned long phys)
{
	static char *lb;
	struct kmsg_dump_iter it;
	size_t len = 0;
	unsigned char *d;
	unsigned int i, chk = 0;
	static unsigned int dseq;

	if (!lb)
		lb = kmalloc(WB32_LB_SZ, GFP_KERNEL);
	if (!lb)
		return;
	kmsg_dump_rewind(&it);
	if (!kmsg_dump_get_buffer(&it, false, lb, WB32_LB_SZ, &len) || !len)
		return;
	d = (unsigned char *)__va(phys);
	memcpy(d + 16, lb, len);
	for (i = 0; i < len; i++)
		chk += (unsigned char)lb[i];
	((u32 *)d)[0] = 0x474c4257U;	/* "WBLG" */
	((u32 *)d)[1] = ++dseq;
	((u32 *)d)[2] = (u32)len;
	((u32 *)d)[3] = chk;
	((u32 *)d)[4] = (u32)jiffies;
	dsb(sy);
	flush_cache_all();
}
/* ---- end WB32_REASON ---- */
'''

TARGETS = {
    'kernel/reboot.c': [
        (r'void kernel_restart\(char \*cmd\)\s*\n\{', 1, 'cmd'),
        (r'void kernel_power_off\(void\)\s*\n\{', 2, 'NULL'),
        (r'void emergency_restart\(void\)\s*\n\{', 3, 'NULL'),
        (r'void orderly_reboot\(void\)\s*\n\{', 4, 'NULL'),
        (r'void orderly_poweroff\(bool force\)\s*\n\{', 5, 'NULL'),
    ],
    'kernel/panic.c': [
        (r'void panic\(const char \*fmt, \.\.\.\)\s*\n\{', 6, 'fmt'),
    ],
    'drivers/thermal/thermal_core.c': [
        (r'void thermal_zone_device_critical\(struct thermal_zone_device \*tz\)\s*\n\{',
         7, 'NULL'),
        (r'void thermal_zone_device_critical_shutdown\(struct thermal_zone_device \*tz\)\s*\n\{',
         8, 'NULL'),
        (r'void thermal_zone_device_critical_reboot\(struct thermal_zone_device \*tz\)\s*\n\{',
         9, 'NULL'),
    ],
}

DD_FILE = 'drivers/base/dd.c'
DD_ANCHOR = '\t\tdev_dbg(dev, "Retrying from deferred list\\n");\n'
DD_CODE = r"""
		/* WB32_REASON: deferred probe 前：记录设备名 + 落盘 dmesg 到 0x9f020000 */
		{
			static unsigned int wb32_seqn;
			unsigned char *dd = (unsigned char *)__va(0x9f000e00UL);
			const char *nm = dev_name(dev);
			unsigned int k, sl = wb32_seqn & 7;

			for (k = 0; k < 30 && nm[k]; k++)
				dd[32 * sl + k] = (unsigned char)nm[k];
			dd[32 * sl + k] = 0;
			*(volatile u32 *)__va(0x9f000df8UL) = ++wb32_seqn;
			dsb(sy);
			flush_cache_all();
			wb32_dumpdmesg(0x9f020000UL);	/* 进 probe 之前的日志 */
		}
"""


def insert_helpers(s):
    """放在文件头部 include 之后再插入 helper，避免 u32/jiffies 未定义。"""
    head = s[:8000]
    idx = head.rfind('#include')
    if idx < 0:
        return None
    end = s.index('\n', idx) + 1
    return s[:end] + HELPERS + s[end:]


def main():
    total = 0
    for rel, targets in TARGETS.items():
        path = os.path.join(ROOT, rel)
        if not os.path.exists(path):
            print('[wb32_reason] MISSING %s' % rel)
            continue
        s = open(path).read()
        if MARK in s:
            print('[wb32_reason] %s already patched' % rel)
            continue
        body = insert_helpers(s)
        if body is None:
            print('[wb32_reason] no #include in %s' % rel)
            continue
        s = body
        n = 0
        for pat, rid, sexpr in targets:
            m = re.search(pat, s)
            if not m:
                print('[wb32_reason] anchor missing: %s id=%d' % (rel, rid))
                continue
            ins = '\n\twb32_rr(%d, (const char *)%s);\t/* WB32_REASON */' % (rid, sexpr)
            s = s[:m.end()] + ins + s[m.end():]
            n += 1
        open(path, 'w').write(s)
        print('[wb32_reason] %s: %d site(s)' % (rel, n))
        total += n

    path = os.path.join(ROOT, DD_FILE)
    if os.path.exists(path):
        s = open(path).read()
        if DD_ANCHOR in s and 'wb32_seqn' not in s:
            body = insert_helpers(s)
            s = body if body else s
            s = s.replace(DD_ANCHOR, DD_ANCHOR + DD_CODE, 1)
            # probe 之后：再落盘一份到 0x9f030000（判断是否死在某个 probe 里面）
            post_anchor = '\t\tbus_probe_device(dev);\n\t\tmutex_lock(&deferred_probe_mutex);'
            if post_anchor in s:
                s = s.replace(post_anchor,
                              post_anchor + '\n\t\twb32_dumpdmesg(0x9f030000UL);\t/* WB32_REASON post */', 1)
                print('[wb32_reason] dd.c post-probe dump inserted')
            else:
                print('[wb32_reason] dd.c post anchor missing')
            open(path, 'w').write(s)
            print('[wb32_reason] dd.c device ring inserted')
            total += 1
        else:
            print('[wb32_reason] dd.c anchor missing / already patched')

    print('[wb32_reason] done, %d site(s)' % total)
    if total == 0:
        sys.exit(1)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""WB32 kernel-log-to-eMMC probe for msm8916-mainline (wip/msm8916/7.0).

Problem this solves:
  The device hangs (black screen) and the operator power-cycles it.  DDR
  ramoops and the LK log ring are both in DDR -> lost on power cut.  LK's
  wb_ramdump_flush() only runs right before jumping to the kernel, i.e. it
  copies an *empty* ramoops; the kernel's own console output is never
  persisted.  Result: no logs at all from a hang + power-cut.

What this patch injects:
  A late_initcall that starts a kthread which, every ~1.5s, snapshots the
  kernel log buffer via kmsg_dump_get_buffer() and writes it to the GPT
  "reserved" partition (/dev/mmcblk0p30, 10MB, unused) using filp_open() +
  kernel_write().  eMMC survives power cut, so after reboot the operator can
  dump the partition with `fastboot oem read-partition reserved` and read the
  last kernel log before the hang.

Layout written to the reserved partition (raw, offset 0):
  magic  "WBKL" (0x4C4B4257 LE) + u32 seq + u32 len + u32 csum + payload
  The payload is the tail of dmesg (youngest records first from the iterator,
  then reversed conceptually by kmsg_dump_get_buffer which returns newest
  window).  Each write is a single 64KB record at offset 0 so it is easy to
  read back; we keep it simple and idempotent.

Also keeps a DDR stage mark (now safe: the helper is called only from
late_initcall onward, after paging_init) written to 0x9f000180.. for a
quick `fastboot oem debug readl` sanity check (warm resets only).

Idempotent: re-running does nothing if the marker is present.

Input: path to the mlinux32 kernel tree.
"""
import os
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else 'mlinux32'
MAIN = os.path.join(ROOT, 'init', 'main.c')
MARK = 'WB32_KLOG: init, starting logger thread'

PROBE_CODE = r'''
/* ---- WB32 kernel-log-to-eMMC probe (injected by wb32_klog_patch.py) ---- */
#include <linux/kmsg_dump.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/uaccess.h>
#include <linux/kthread.h>
#include <linux/delay.h>
#include <linux/slab.h>
#include <linux/vmalloc.h>

#define WB_KLOG_DEV      "/dev/mmcblk0p30"   /* GPT "reserved", 10MB, unused */
#define WB_KLOG_MAGIC    0x4c4b4257U          /* "WBKL" little-endian */
#define WB_KLOG_BUFSZ    (48 * 1024)          /* payload kept well under 64KB */
#define WB_KLOG_RAMMARK  0x9f000180UL

struct wb_klog_hdr {
	u32 magic;
	u32 seq;
	u32 len;
	u32 csum;
};

static int wb32_klog_thread(void *arg)
{
	struct kmsg_dump_iter iter;
	struct wb_klog_hdr *hdr;
	struct file *filp;
	loff_t pos = 0;
	char *buf;
	size_t len = 0;
	u32 csum = 0, seq = 0;
	int i;

	buf = vmalloc(WB_KLOG_BUFSZ + sizeof(*hdr));
	if (!buf) {
		pr_err("WB32_KLOG: vmalloc failed\n");
		return -ENOMEM;
	}
	hdr = (struct wb_klog_hdr *)buf;

	/* Let block layer / devtmpfs settle before first write. */
	set_current_state(TASK_INTERRUPTIBLE);
	schedule_timeout(HZ * 4);

	while (!kthread_should_stop()) {
		/* Snapshot the youngest dmesg records. */
		kmsg_dump_rewind(&iter);
		if (kmsg_dump_get_buffer(&iter, false,
					 buf + sizeof(*hdr), WB_KLOG_BUFSZ, &len) &&
		    len > 16) {
			/* DDR stage mark (safe here: long after paging_init). */
			*(volatile u32 *)__va(WB_KLOG_RAMMARK) =
				0xa2000000U | (seq & 0xff);

			hdr->magic = WB_KLOG_MAGIC;
			hdr->seq = ++seq;
			hdr->len = (u32)len;
			csum = 0;
			for (i = 0; i < (int)len; i++)
				csum += (unsigned char)buf[sizeof(*hdr) + i];
			hdr->csum = csum;

			filp = filp_open(WB_KLOG_DEV, O_WRONLY, 0);
			if (!IS_ERR(filp)) {
				pos = 0;
				kernel_write(filp, buf, sizeof(*hdr) + len, &pos);
				filp_close(filp, NULL);
				pr_err("WB32_KLOG: wrote seq=%u len=%zu -> %s\n",
				       seq, len, WB_KLOG_DEV);
			} else {
				pr_err("WB32_KLOG: filp_open %s failed (%ld)\n",
				       WB_KLOG_DEV, PTR_ERR(filp));
			}
		}
		set_current_state(TASK_INTERRUPTIBLE);
		schedule_timeout((HZ * 3) / 2);   /* 1.5s */
	}
	vfree(buf);
	return 0;
}

static int __init wb32_klog_init(void)
{
	struct task_struct *t;

	pr_err("WB32_KLOG: init, starting logger thread\n");
	t = kthread_run(wb32_klog_thread, NULL, "wb32_klog");
	if (IS_ERR(t))
		pr_err("WB32_KLOG: kthread_run failed (%ld)\n", PTR_ERR(t));
	return 0;
}
late_initcall(wb32_klog_init);
/* ---- end WB32 kernel-log-to-eMMC probe ---- */
'''


def fail(msg):
    print('[wb32_klog] ERROR: ' + msg)
    sys.exit(1)


def main():
    s = open(MAIN).read()
    if MARK in s:
        print('[wb32_klog] already injected, nothing to do')
        return
    # Insert probe block right before the first __initcall / late_initcall
    # section is fine; appending at EOF is simplest and safe for a module-style
    # late_initcall. init/main.c ends with kernel_init_freeable(); appending is OK.
    if not s.rstrip().endswith('}'):
        fail('unexpected main.c tail')
    s = s.rstrip() + '\n\n' + PROBE_CODE
    open(MAIN, 'w').write(s)
    print('[wb32_klog] injected log-to-eMMC late_initcall into %s' % MAIN)
    print('[wb32_klog] target partition: %s (GPT reserved, 10MB)' % WB_KLOG_DEV
          if 'WB_KLOG_DEV' in globals() else
          '[wb32_klog] target partition: /dev/mmcblk0p30 (GPT reserved, 10MB)')


if __name__ == '__main__':
    main()

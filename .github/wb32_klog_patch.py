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
#include <linux/sched.h>         /* WB32: task list walk */
#include <linux/cred.h>          /* WB32: task->cred */
#include <linux/rcupdate.h>      /* WB32: rcu_read_lock */
#include <linux/device.h>        /* WB32: bus_for_each_dev */
#include <linux/platform_device.h> /* WB32: platform_bus_type */
#include <linux/pid.h>           /* WB32: pid_task/find_vpid */
#include <linux/jiffies.h>       /* WB32: rawlog 时间戳 */

#define WB_KLOG_DEV      "/dev/mmcblk0p30"   /* GPT "reserved", 10MB, unused */
#define WB_KLOG_MAGIC    0x4c4b4257U          /* "WBKL" little-endian */
#define WB_KLOG_BUFSZ    (48 * 1024)          /* payload kept well under 64KB */
#define WB_KLOG_RAMMARK  0x9f000180UL

/* WB32: userland milestone probes in spare DDR blackbox slots 0x220..0x240.
 * Values are magic 0xeX000000 | state.  Written from the klog kthread (runs
 * long after free_initmem, helpers here are NOT __init).  These let us tell
 * how far Android userspace got without relying on the framebuffer or eMMC:
 *   0x220 = klog thread alive/round (0xe10000NN)
 *   0x224 = /init exec seen?       (0xe2000001) - task comm "init"
 *   0x228 = adbd exec seen?        (0xe2000002) - task comm "adbd"
 *   0x22c = vold exec seen?        (0xe2000003) - task comm "vold"
 *   0x230 = zygote exec seen?      (0xe2000004) - task comm "zygote*"
 *   0x234 = servicemanager seen?   (0xe2000005) - task comm "servicemana*"
 *   0x238 = /dev/mmcblk0 present?  (0xe3000001) - eMMC block dev appeared
 *   0x23c = total task count       (0xe40000NN, low 12 bits)
 */
#define WB32_SLOT_ROUND  0x9f000220UL
#define WB32_SLOT_INIT   0x9f000224UL
#define WB32_SLOT_ADBD   0x9f000228UL
#define WB32_SLOT_VOLD   0x9f00022cUL
#define WB32_SLOT_ZYGOTE 0x9f000230UL
#define WB32_SLOT_SVC    0x9f000234UL
#define WB32_SLOT_MMC    0x9f000238UL
#define WB32_SLOT_TASKS  0x9f00023cUL

/* Scan the task list for a comm prefix (userspace process name).  Prefix
 * match handles Android names like "zygote64", "servicemanager".  Called
 * from process context with rcu_read_lock held by caller. */
static int wb32_task_seen(const char *prefix)
{
	struct task_struct *p;
	int n = strlen(prefix);
	for_each_process(p) {
		if (!strncmp(p->comm, prefix, n))
			return 1;
	}
	return 0;
}

/* WB32: 这块 DDR 是走 dcache 的线性映射，裸 store 只落在 cache 里，回到
 * LK（热复位、cache 丢失）读到的还是旧内容 —— 之前 0x3f8/0x400 一直读到
 * 0xaa 垃圾就是这个原因。diag 补丁的 wb32_ddr_write() 每次都 flush_cache_all()，
 * 所以它写的槽位（0x100..0x1f0）一直很干净。这里照做。
 */
#include <asm/cacheflush.h>
#include <asm/barrier.h>

static inline void wb32_klog_wr(unsigned long phys, unsigned int val)
{
	*(volatile u32 *)__va(phys) = val;
	dsb(sy);
	flush_cache_all();
}

/* ---- WB32: 整段 dmesg 裸灌 DDR（复位后仍可读） ----
 * reserved 窗口已扩到 256KB，本通道用上半区 0x9f020000..0x9f03ffff。
 * 布局：[0]=magic "WBLG"  [1]=seq  [2]=len  [3]=chk  [16..]=文本
 */
#define WB32_RAW_BASE  0x9f020000UL
#define WB32_RAW_MAGIC 0x474c4257U
#define WB32_RAW_MAX   (24 * 1024)	/* 尾部 24KB，readl 遍历约 3 分钟 */

static void wb32_rawlog(const char *buf, unsigned int len)
{
	static unsigned int rseq;
	unsigned char *d;
	unsigned int i, chk = 0;

	if (len > WB32_RAW_MAX) {	/* 只留最新的一段 */
		buf += len - WB32_RAW_MAX;
		len = WB32_RAW_MAX;
	}
	d = (unsigned char *)__va(WB32_RAW_BASE);
	memcpy(d + 16, buf, len);
	for (i = 0; i < len; i++)
		chk += (unsigned char)buf[i];
	((u32 *)d)[0] = WB32_RAW_MAGIC;
	((u32 *)d)[1] = ++rseq;
	((u32 *)d)[2] = len;
	((u32 *)d)[3] = chk;
	((u32 *)d)[4] = (u32)jiffies;	/* 最后一次落盘的时刻 */
	dsb(sy);
	flush_cache_all();
}

static void wb32_scan_userspace(unsigned int round)
{
	struct task_struct *p;
	unsigned int ntasks = 0;

	rcu_read_lock();
	for_each_process(p)
		ntasks++;
	if (wb32_task_seen("init"))
		wb32_klog_wr(WB32_SLOT_INIT, 0xe2000001U);
	if (wb32_task_seen("adbd"))
		wb32_klog_wr(WB32_SLOT_ADBD, 0xe2000002U);
	if (wb32_task_seen("vold"))
		wb32_klog_wr(WB32_SLOT_VOLD, 0xe2000003U);
	if (wb32_task_seen("zygote"))
		wb32_klog_wr(WB32_SLOT_ZYGOTE, 0xe2000004U);
	if (wb32_task_seen("servicemana"))
		wb32_klog_wr(WB32_SLOT_SVC, 0xe2000005U);
	rcu_read_unlock();

	wb32_klog_wr(WB32_SLOT_TASKS, 0xe4000000U | (ntasks & 0xfff));
	wb32_klog_wr(WB32_SLOT_ROUND, 0xe1000000U | (round & 0xff));

	/* Probe eMMC block device without holding any lock. */
	{
		struct file *f = filp_open("/dev/mmcblk0", O_RDONLY, 0);
		if (!IS_ERR(f)) {
			wb32_klog_wr(WB32_SLOT_MMC, 0xe3000001U);
			filp_close(f, NULL);
		}
	}
}


/* ---- WB32: /probe.log -> DDR (无块设备、无 devmem、无 pstore 的可靠通道) ----
 * 用户态 init 把探针结果写成纯文本 /probe.log（ramfs 里），内核线程每轮读出来
 * 打包进 DDR 空槽，fastboot 直接 readl 就能拿到，完全绕开：
 *   - /dev/mem（CONFIG_STRICT_DEVMEM 可能禁掉）
 *   - /dev/mmcblk0pXX（现在 eMMC probe -517，压根没有块设备）
 *   - ramoops（位翻转严重，实测不可信）
 * 编码：每个 word 只放 2 个 ASCII 字符到低 16 位（高 16 位不可靠，会被翻转）。
 *   0x9f0003f8 = 0xa5xxxxxx | 长度（低 16 位），0xa5ff00ee = /probe.log 不存在
 *   0x9f000400..0x9f000ffc = 载荷，共 0x300 words = 1536 字节
 */
#define WB32_LOG_MARK   0x9f0003f8UL
#define WB32_LOG_BASE   0x9f000400UL
#define WB32_LOG_WORDS  0x300
#define WB32_LOG_MAX    (WB32_LOG_WORDS * 2)

static void wb32_dump_probe_log(void)
{
	struct file *f;
	loff_t pos = 0;
	int n, i;
	static char kb[WB32_LOG_MAX];

	f = filp_open("/probe.log", O_RDONLY, 0);
	if (IS_ERR(f)) {
		wb32_klog_wr(WB32_LOG_MARK, 0xa5ff00eeU);
		return;
	}
	n = kernel_read(f, kb, WB32_LOG_MAX, &pos);
	filp_close(f, NULL);
	if (n < 0)
		n = 0;
	for (i = 0; i < WB32_LOG_WORDS; i++) {
		unsigned int c0 = (2 * i < n) ? (unsigned char)kb[2 * i] : 0;
		unsigned int c1 = (2 * i + 1 < n) ? (unsigned char)kb[2 * i + 1] : 0;
		*(volatile u32 *)__va(WB32_LOG_BASE + 4 * i) = c0 | (c1 << 8);  /* bulk, 末尾统一 flush */
	}
	dsb(sy);
	flush_cache_all();
	wb32_klog_wr(WB32_LOG_MARK, 0xa5000000U | ((unsigned int)n & 0xffff));
}

/* ---- WB32: 没有 driver 的 platform device 名单 -> DDR 0x9f000a00.. ----
 * eMMC 一直 -517 EPROBE_DEFER，需要知道到底哪些 device 还没绑定驱动。
 * 编码：每个 device 占 4 个 word（16 字节）= 8 个字符，每 word 低 16 位放
 * 2 个 ASCII 字符（高 16 位不可靠），32 条；0x9f000bf8 = 条数。
 * PID1 的 comm 前 8 字符写到 0x9f000c00..0x9f000c0c，用来确认 /init 是否真被 exec。
 */
#define WB32_UB_BASE   0x9f000a00UL
#define WB32_UB_MAX    32
#define WB32_UB_CNT    0x9f000bf8UL
#define WB32_PID1_BASE 0x9f000c00UL

static void wb32_wr_str8(unsigned long phys, const char *s)
{
	int k, n = (int)strlen(s);
	unsigned int w;

	for (k = 0; k < 4; k++) {
		unsigned int c0 = (2 * k < n) ? (unsigned char)s[2 * k] : 0;
		unsigned int c1 = (2 * k + 1 < n) ? (unsigned char)s[2 * k + 1] : 0;
		w = c0 | (c1 << 8);
		*(volatile u32 *)__va(phys + 4 * k) = w;
	}
}

static int wb32_ub_cb(struct device *dev, void *data)
{
	int *pi = data;

	if (!dev->driver) {
		if (*pi >= WB32_UB_MAX)
			return 1;
		wb32_wr_str8(WB32_UB_BASE + 16 * (*pi), dev_name(dev));
		(*pi)++;
	}
	return 0;
}

static void wb32_dump_unbound(void)
{
	struct task_struct *p1;
	int i, n = 0;

	for (i = 0; i < WB32_UB_MAX; i++) {
		*(volatile u32 *)__va(WB32_UB_BASE + 16 * i) = 0;
		*(volatile u32 *)__va(WB32_UB_BASE + 16 * i + 4) = 0;
		*(volatile u32 *)__va(WB32_UB_BASE + 16 * i + 8) = 0;
		*(volatile u32 *)__va(WB32_UB_BASE + 16 * i + 12) = 0;
	}
	bus_for_each_dev(&platform_bus_type, NULL, &n, wb32_ub_cb);

	rcu_read_lock();
	p1 = pid_task(find_vpid(1), PIDTYPE_PID);
	if (p1)
		wb32_wr_str8(WB32_PID1_BASE, p1->comm);
	rcu_read_unlock();

	dsb(sy);
	flush_cache_all();
	wb32_klog_wr(WB32_UB_CNT, (unsigned int)n);
}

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

	/* WB32: 尽量早起（复位只有 2~3 秒窗口），首次只等 200ms。 */
	set_current_state(TASK_INTERRUPTIBLE);
	schedule_timeout(HZ / 5);

	while (!kthread_should_stop()) {
		/* WB32: 重活（task walk / probe.log / unbound 名单）每 20 轮一次，
		 * 否则每 200ms 一轮开销太大，也会把 dmesg 自己刷满。 */
		if ((seq % 20) == 0) {
			wb32_scan_userspace(seq);
			wb32_dump_probe_log();
			wb32_dump_unbound();
		}

		/* Snapshot the youngest dmesg records. */
		kmsg_dump_rewind(&iter);
		if (kmsg_dump_get_buffer(&iter, false,
					 buf + sizeof(*hdr), WB_KLOG_BUFSZ, &len) &&
		    len > 16) {
			/* WB32: 整段 dmesg 裸灌 DDR 0x9f020000，复位后仍可读 */
			wb32_rawlog(buf + sizeof(*hdr), (unsigned int)len);
			/* DDR stage mark (safe here: long after paging_init). */
			wb32_klog_wr(WB_KLOG_RAMMARK, 0xa2000000U | (seq & 0xff));

			hdr->magic = WB_KLOG_MAGIC;
			hdr->seq = ++seq;
			hdr->len = (u32)len;
			csum = 0;
			for (i = 0; i < (int)len; i++)
				csum += (unsigned char)buf[sizeof(*hdr) + i];
			hdr->csum = csum;

			/* eMMC 只每 20 轮试一次：失败会 pr_err，太勤会把 dmesg 刷满 */
			if ((seq % 20) == 1) {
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
		}
		set_current_state(TASK_INTERRUPTIBLE);
		schedule_timeout(HZ / 5);   /* 200ms */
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

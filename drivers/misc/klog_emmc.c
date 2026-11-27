/*
 * klog_emmc.c - dump kernel printk log to eMMC raw sectors
 *
 * Captures all printk output through a console driver, buffers it in RAM,
 * and continuously snapshots it to a reserved raw area of the eMMC so the
 * log survives a hang / power loss and can be read back from 9006 (EDL):
 *
 *     dd if=/dev/sda of=klog.bin bs=512 skip=4352 count=64
 *
 * Region: LBA 4352..4415 (32KB). It sits in the GPT reserved area, outside
 * every partition, and does not overlap the LK log at LBA 4096.
 *
 * v2 design notes (important):
 *  - The flush engine is a kthread started at core_initcall and it POLLS for
 *    the block device instead of waiting for late_initcall. A driver probe
 *    that hangs before late_initcall would otherwise leave nothing on disk.
 *  - Each flush writes the WHOLE 32KB buffer (zero padded), so the on-disk
 *    image is always a self-consistent snapshot of the first 32KB of log
 *    rather than a wrapped/rotated ring.
 *
 * This is a bring-up/debug aid for the Y23L kernel port.
 */

#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/init.h>
#include <linux/console.h>
#include <linux/kthread.h>
#include <linux/delay.h>
#include <linux/sched.h>
#include <linux/spinlock.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/bio.h>
#include <linux/fs.h>
#include <linux/blkdev.h>
#include <linux/major.h>
#include <linux/kdev_t.h>
#include <linux/jiffies.h>
#include <linux/string.h>
#include <linux/mm.h>
#include <linux/gfp.h>

#define KLOG_LBA_START	 4352
#define KLOG_SECTORS	 64
#define KLOG_BUFSZ	 (KLOG_SECTORS * 512)
#define KLOG_PAGES	 (KLOG_BUFSZ / PAGE_SIZE)

static char *klog_buf;			/* page aligned, KLOG_BUFSZ */
static char *klog_snap;			/* page aligned, flush bounce buffer */
static size_t klog_len;
static int klog_dirty;
static DEFINE_SPINLOCK(klog_lock);

static struct block_device *klog_bdev;
static int klog_dev_ready;
static int klog_stop;
static struct task_struct *klog_task;

/* ---- console hook: every printk line lands here ---- */
static void klog_console_write(struct console *co, const char *s,
			       unsigned int count)
{
	unsigned long flags;
	size_t room;

	spin_lock_irqsave(&klog_lock, flags);
	if (klog_buf) {
		room = KLOG_BUFSZ - klog_len;
		if (room && count) {
			if (count > room)
				count = room;
			memcpy(klog_buf + klog_len, s, count);
			klog_len += count;
			klog_dirty = 1;
		}
	}
	spin_unlock_irqrestore(&klog_lock, flags);
}

static struct console klog_console = {
	.name	= "klogemmc",
	.write	= klog_console_write,
	.flags	= CON_PRINTBUFFER | CON_ENABLED,
	.index	= -1,
};

/* ---- snapshot the buffer, then write the whole 32KB in one bio ---- */
static int klog_dump(void)
{
	struct bio *bio;
	size_t len;
	unsigned long flags;
	int i, ret;

	if (!klog_bdev || !klog_buf || !klog_snap)
		return -ENODEV;

	spin_lock_irqsave(&klog_lock, flags);
	len = klog_len;
	if (len > KLOG_BUFSZ)
		len = KLOG_BUFSZ;
	if (len)
		memcpy(klog_snap, klog_buf, len);
	klog_dirty = 0;
	spin_unlock_irqrestore(&klog_lock, flags);

	if (!len)
		return 0;

	memset(klog_snap + len, 0, KLOG_BUFSZ - len);

	bio = bio_alloc(GFP_NOIO, KLOG_PAGES);
	if (!bio)
		return -ENOMEM;

	bio->bi_bdev = klog_bdev;
	bio->bi_sector = KLOG_LBA_START;
	for (i = 0; i < KLOG_PAGES; i++)
		bio_add_page(bio, virt_to_page(klog_snap + i * PAGE_SIZE),
			     PAGE_SIZE, 0);

	ret = submit_bio_wait(WRITE, bio);
	bio_put(bio);
	return ret;
}

/* ---- try to open the whole eMMC by dev_t (no /dev node needed) ---- */
static int klog_try_open(void)
{
	struct block_device *bdev;

	bdev = blkdev_get_by_dev(MKDEV(MMC_BLOCK_MAJOR, 0), FMODE_WRITE, NULL);
	if (IS_ERR(bdev)) {
		klog_bdev = NULL;
		return -ENODEV;
	}
	klog_bdev = bdev;
	klog_dev_ready = 1;
	return 0;
}

static int klog_thread(void *unused)
{
	int opened_reported = 0;

	while (!klog_stop) {
		if (!klog_dev_ready) {
			if (klog_try_open() == 0 && !opened_reported) {
				opened_reported = 1;
				pr_info("klog_emmc: block device open, flushing\n");
			}
		}

		if (klog_dev_ready && klog_dirty)
			klog_dump();

		/* 100ms cadence: close enough to "real time" and cheap. */
		msleep(100);
	}
	return 0;
}

static int __init klog_emmc_console_init(void)
{
	/* console_init() runs inside start_kernel(), before the scheduler
	 * and workqueues are alive, so stay with an atomic allocation. */
	klog_buf = (char *)__get_free_pages(GFP_ATOMIC | __GFP_ZERO,
					    get_order(KLOG_BUFSZ));
	klog_snap = (char *)__get_free_pages(GFP_ATOMIC | __GFP_ZERO,
					     get_order(KLOG_BUFSZ));

	/* Register early so CON_PRINTBUFFER replays the pre-existing log_buf
	 * into our RAM buffer. */
	register_console(&klog_console);
	return 0;
}
console_initcall(klog_emmc_console_init);

static int __init klog_emmc_early_init(void)
{
	if (!klog_buf)
		pr_err("klog_emmc: buffer alloc failed\n");

	/* Start the flusher as early as a kthread can exist. It polls for
	 * mmcblk0 so we start dumping the moment the block layer is up. */
	klog_task = kthread_run(klog_thread, NULL, "klog-emmc");
	if (IS_ERR(klog_task))
		klog_task = NULL;

	pr_info("klog_emmc: flusher started, LBA %d..%d\n",
		KLOG_LBA_START, KLOG_LBA_START + KLOG_SECTORS - 1);
	return 0;
}
core_initcall(klog_emmc_early_init);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("dump printk to eMMC raw sectors for bring-up debugging");

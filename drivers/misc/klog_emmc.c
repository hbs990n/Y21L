/*
 * klog_emmc.c - dump kernel printk log to eMMC raw sectors
 *
 * Captures all printk output through a console driver, buffers it in RAM,
 * and periodically writes it to a reserved raw area of the eMMC so the log
 * survives a hang / power loss and can be read back from 9006 (EDL) mode:
 *
 *     dd if=/dev/sda of=klog.bin bs=512 skip=4352 count=64
 *
 * Region: LBA 4352..4415 (32KB). It sits in the GPT reserved area, outside
 * every partition, and does not overlap the LK log at LBA 4096.
 *
 * This is a bring-up/debug aid for the Y23L kernel port.
 */

#include <linux/module.h>
#include <linux/init.h>
#include <linux/console.h>
#include <linux/workqueue.h>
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
#include <linux/atomic.h>
#include <linux/mm.h>

#define KLOG_LBA_START   4352
#define KLOG_SECTORS     64
#define KLOG_BUFSZ       (KLOG_SECTORS * 512)

static char klog_buf[KLOG_BUFSZ];
static size_t klog_len;
static DEFINE_SPINLOCK(klog_lock);
static DEFINE_MUTEX(klog_flush_mutex);

static struct block_device *klog_bdev;
static unsigned int klog_sector = KLOG_LBA_START;
static int klog_dev_ready;

static struct work_struct klog_work;
static struct delayed_work klog_dwork;
static atomic_t klog_in_flush = ATOMIC_INIT(0);

/* ---- console hook: every printk line lands here ---- */
static void klog_console_write(struct console *co, const char *s, unsigned int count)
{
	unsigned long flags;
	size_t room;

	/* Avoid recursion: bio/block-layer printk while we are flushing. */
	if (atomic_read(&klog_in_flush))
		return;

	spin_lock_irqsave(&klog_lock, flags);
	room = KLOG_BUFSZ - klog_len;
	if (room && count) {
		if (count > room)
			count = room;
		memcpy(klog_buf + klog_len, s, count);
		klog_len += count;
	}
	spin_unlock_irqrestore(&klog_lock, flags);

	/* Enough accumulated -> schedule an immediate flush (only once
	 * the delayed flush loop has been started in late_initcall). */
	if (klog_dev_ready && klog_len >= 512)
		schedule_work(&klog_work);
}

static struct console klog_console = {
	.name	= "klogemmc",
	.write	= klog_console_write,
	.flags	= CON_PRINTBUFFER | CON_ENABLED,
	.index	= -1,
};

/* ---- raw sector write via bio (bypasses any filesystem) ---- */
static int klog_write_sector(unsigned int sector, const char *buf)
{
	struct bio *bio;
	struct page *page;
	char *p;
	int ret;

	page = alloc_page(GFP_NOIO);
	if (!page)
		return -ENOMEM;
	p = page_address(page);
	memcpy(p, buf, 512);

	bio = bio_alloc(GFP_NOIO, 1);
	if (!bio) {
		__free_page(page);
		return -ENOMEM;
	}

	bio->bi_bdev = klog_bdev;
	bio->bi_sector = sector;
	bio_add_page(bio, page, 512, 0);

	ret = submit_bio_wait(WRITE, bio);
	bio_put(bio);
	__free_page(page);
	return ret;
}

/* ---- try to open the whole eMMC by dev_t (no /dev node needed) ---- */
static void klog_try_open(void)
{
	struct block_device *bdev;

	bdev = blkdev_get_by_dev(MKDEV(MMC_BLOCK_MAJOR, 0), FMODE_WRITE, NULL);
	if (IS_ERR(bdev)) {
		klog_bdev = NULL;
		klog_dev_ready = 0;
		return;
	}
	klog_bdev = bdev;
	klog_dev_ready = 1;
}

/* ---- flush buffered log to eMMC ---- */
static void klog_flush(struct work_struct *work)
{
	static char tmp[KLOG_BUFSZ];
	unsigned long flags;
	size_t len, pad;
	unsigned int sectors, i;
	int ret;

	if (atomic_cmpxchg(&klog_in_flush, 0, 1) != 0)
		return;

	mutex_lock(&klog_flush_mutex);

	if (!klog_dev_ready)
		klog_try_open();
	if (!klog_dev_ready)
		goto resched;

	spin_lock_irqsave(&klog_lock, flags);
	len = klog_len;
	if (len) {
		if (len > KLOG_BUFSZ)
			len = KLOG_BUFSZ;
		memcpy(tmp, klog_buf, len);
		klog_len = 0;
	}
	spin_unlock_irqrestore(&klog_lock, flags);

	if (!len)
		goto resched;

	sectors = (len + 511) / 512;
	pad = (size_t)sectors * 512 - len;
	if (pad)
		memset(tmp + len, 0, pad);

	for (i = 0; i < sectors; i++) {
		ret = klog_write_sector(klog_sector, tmp + (size_t)i * 512);
		if (ret)
			break;
		klog_sector++;
		if (klog_sector >= KLOG_LBA_START + KLOG_SECTORS)
			klog_sector = KLOG_LBA_START;
	}

resched:
	mutex_unlock(&klog_flush_mutex);
	atomic_set(&klog_in_flush, 0);
	/* Periodic safety net: also flush short tails before a hang. */
	schedule_delayed_work(&klog_dwork, msecs_to_jiffies(250));
}

static int __init klog_emmc_late_init(void)
{
	INIT_WORK(&klog_work, klog_flush);
	INIT_DELAYED_WORK(&klog_dwork, klog_flush);
	klog_try_open();
	/* Start the periodic flush loop now that workqueue/block layer exist. */
	schedule_delayed_work(&klog_dwork, msecs_to_jiffies(250));
	return 0;
}
late_initcall(klog_emmc_late_init);

static int __init klog_emmc_console_init(void)
{
	/* Register early so CON_PRINTBUFFER replays the pre-existing log_buf
	 * into our RAM buffer. No work is scheduled here - flushing starts
	 * in late_initcall once the block layer is ready. */
	register_console(&klog_console);
	return 0;
}
console_initcall(klog_emmc_console_init);

/*
 * kboot_fb.c - paint boot progress markers straight into the LK splash
 * framebuffer, for boards with no working UART/console and a kernel that
 * hangs before any driver (and therefore before any log can be persisted).
 *
 * The panel on this board is a DSI command-mode panel: LK leaves MDSS/MDP
 * pushing frames out of the reserved framebuffer region described in the
 * device tree as
 *
 *	qcom,mdss_fb_primary { qcom,memblock-reserve = <0x83200000 0xfa0000>; }
 *
 * so any write we make into that physical region shows up on screen without
 * needing a single driver to be probed.
 *
 * Each stage paints one more white 34x34 block in a row at y=130; the number
 * of blocks on screen after the hang tells us how far the kernel got.
 * Stage 1 additionally paints a red band over the top 120 rows, which is the
 * unmistakable "the kernel is definitely running" signal.
 *
 * Stages:
 *   1  end of setup_arch()          (arch/arm/kernel/setup.c)
 *   2  early_initcall
 *   3  core_initcall
 *   4  postcore_initcall
 *   5  arch_initcall
 *   6  subsys_initcall
 *   7  fs_initcall
 *   8  device_initcall
 *   9  late_initcall
 */

#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/init.h>
#include <linux/types.h>
#include <linux/io.h>
#include <asm/memory.h>
#include <asm/cacheflush.h>

/* Framebuffer reserved by LK / MDSS (see qcom,mdss_fb_primary in dt.img). */
#define FB_PHYS		0x83200000UL
#define FB_W		480
#define FB_H		854
#define FB_STRIDE	(FB_W * 4)
#define FB_SIZE		(FB_STRIDE * FB_H)

#define COL_BAND	0xffc00000	/* opaque red   */
#define COL_BLOCK	0xffffffff	/* opaque white */

static volatile u32 *fbp(void)
{
	return (volatile u32 *)__va(FB_PHYS);
}

static void fb_flush(void)
{
	__cpuc_flush_dcache_area((void *)__va(FB_PHYS), FB_SIZE);
}

static void fb_band(int y, int h, u32 color)
{
	volatile u32 *p = fbp();
	int x, yy, y2 = y + h;

	if (y2 > FB_H)
		y2 = FB_H;
	for (yy = y; yy < y2; yy++)
		for (x = 0; x < FB_W; x++)
			p[yy * FB_W + x] = color;
}

static void fb_block(int idx, u32 color)
{
	volatile u32 *p = fbp();
	int x0 = 6 + idx * 40;
	int y0 = 130;
	int i, j;

	for (j = 0; j < 34; j++) {
		int y = y0 + j;
		if (y >= FB_H)
			break;
		for (i = 0; i < 34; i++) {
			int x = x0 + i;
			if (x >= FB_W)
				break;
			p[y * FB_W + x] = color;
		}
	}
}

void kboot_fb_stage(int n)
{
	if (n <= 0 || n > 16)
		return;

	if (n == 1)
		fb_band(0, 120, COL_BAND);

	fb_block(n - 1, COL_BLOCK);
	fb_flush();
}

#define KBOOT_STAGE_INITCALL(num)					\
	static int __init kboot_fb_##num(void)				\
	{								\
		kboot_fb_stage(num);					\
		return 0;						\
	}

KBOOT_STAGE_INITCALL(2)
early_initcall(kboot_fb_2);

KBOOT_STAGE_INITCALL(3)
core_initcall(kboot_fb_3);

KBOOT_STAGE_INITCALL(4)
postcore_initcall(kboot_fb_4);

KBOOT_STAGE_INITCALL(5)
arch_initcall(kboot_fb_5);

KBOOT_STAGE_INITCALL(6)
subsys_initcall(kboot_fb_6);

KBOOT_STAGE_INITCALL(7)
fs_initcall(kboot_fb_7);

KBOOT_STAGE_INITCALL(8)
device_initcall(kboot_fb_8);

KBOOT_STAGE_INITCALL(9)
late_initcall(kboot_fb_9);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("paint boot progress markers into the LK splash framebuffer");

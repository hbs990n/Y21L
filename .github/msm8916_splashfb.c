// SPDX-License-Identifier: GPL-2.0-only
/*
 * msm8916-splashfb.c - inherit the bootloader framebuffer on MSM8916.
 *
 * The vendor bootloader (and lk2nd) programs the whole display pipeline
 * for the panel - RGB source pipe -> layer mixer -> CTL -> DSI - draws a
 * splash image into a physically contiguous buffer and then jumps into the
 * kernel.  Mainline has no driver for this panel, so the picture freezes on
 * whatever the bootloader left behind: nothing ever re-triggers the MDP
 * kickoff, and a command-mode panel just keeps showing its internal GRAM.
 *
 * This driver reuses that pipeline instead of rebuilding it:
 *
 *   - the pipe geometry (size/stride/framebuffer address) is read back from
 *     the still-running MDP RGB0 registers, so the same code works with the
 *     stock LK and with lk2nd;
 *   - the buffer is mapped into /dev/fb0 so the kernel (fbcon) and
 *     userspace can draw into it;
 *   - a timer re-arms CTL_START a few dozen times per second, which is the
 *     equivalent of lk2nd.pass-simplefb=autorefresh: every pixel written by
 *     the CPU reaches the panel within one refresh period without the
 *     writer having to know anything about MDP.
 *
 * The mdss GDSC must stay powered (see the ALWAYS_ON patch in
 * mainline32_patch.py) and the bootloader clocks must survive
 * (clk_ignore_unused/pd_ignore_unused on the command line).
 *
 * Rendering primitives are implemented here instead of using the cfb and
 * sys helper libraries: the latter are optional Kconfig symbols, and 24bpp
 * fonts are only supported by the sys family, which is not always
 * selectable.
 */

#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/init.h>
#include <linux/io.h>
#include <linux/fb.h>
#include <linux/timer.h>
#include <linux/jiffies.h>
#include <linux/mm.h>
#include <linux/string.h>

/* MDP block base for msm8x16 / msm8916 (see Linux mdp5 msm8x16 config) */
#define MDSS_MDP_BASE		0x01a01000UL
#define MDSS_MDP_SIZE		0x40000UL

/* register offsets relative to MDSS_MDP_BASE */
#define MDP_CTL0_TOP		0x1014
#define MDP_CTL0_START		0x101c
#define MDP_RGB0_SRC_SIZE	0x14000
#define MDP_RGB0_SRC0_ADDR	0x14014
#define MDP_RGB0_YSTRIDE	0x14024
#define MDP_RGB0_SRC_FORMAT	0x14030

#define SPLASHFB_DEF_ADDR	0x83200000UL
#define SPLASHFB_DEF_W		480
#define SPLASHFB_DEF_H		854

struct splashfb {
	struct fb_info *info;
	void __iomem *mdp;
	u8 *screen;
	unsigned long phys;
	unsigned int w, h, bpp, stride;
	struct timer_list timer;
	u32 palette[16];
	bool running;
};

static struct splashfb *splash_priv;

static unsigned long splash_addr = SPLASHFB_DEF_ADDR;
module_param_named(addr, splash_addr, ulong, 0444);
MODULE_PARM_DESC(addr, "physical address of the bootloader framebuffer");

static unsigned int splash_width = SPLASHFB_DEF_W;
module_param_named(width, splash_width, uint, 0444);
MODULE_PARM_DESC(width, "fallback framebuffer width");

static unsigned int splash_height = SPLASHFB_DEF_H;
module_param_named(height, splash_height, uint, 0444);
MODULE_PARM_DESC(height, "fallback framebuffer height");

static unsigned int splash_refresh_ms = 66;
module_param_named(refresh_ms, splash_refresh_ms, uint, 0644);
MODULE_PARM_DESC(refresh_ms, "autorefresh period in milliseconds (0 disables)");

/*
 * Retrigger the MDP CTL so that the pipeline re-fetches the framebuffer.
 * The CTL was already fully configured by the bootloader (interface select,
 * layer mixer binding, command-mode flag), so a bare CTL_START is enough;
 * this is exactly what lk2nd's cont-splash refresh does.
 */
static void splash_kick(struct splashfb *sf)
{
	if (!sf || !sf->running || !sf->mdp)
		return;
	writel_relaxed(1, sf->mdp + MDP_CTL0_START);
	/* make sure the write reaches the block before we return */
	readl_relaxed(sf->mdp + MDP_CTL0_TOP);
}

static void splash_timer_fn(struct timer_list *t)
{
	struct splashfb *sf = splash_priv;

	splash_kick(sf);

	if (sf && splash_refresh_ms)
		mod_timer(&sf->timer,
			  jiffies + msecs_to_jiffies(splash_refresh_ms));
}

/* TRUECOLOR consoles pass a palette index, everything else a raw pixel. */
static inline u32 splash_color(struct fb_info *info, u32 color)
{
	if (info->fix.visual == FB_VISUAL_TRUECOLOR ||
	    info->fix.visual == FB_VISUAL_DIRECTCOLOR)
		return ((u32 *)info->pseudo_palette)[color & 0x0f];
	return color;
}

static inline void splash_put_pixel(u8 *p, unsigned int bytes, u32 color)
{
	p[0] = color & 0xff;
	p[1] = (color >> 8) & 0xff;
	p[2] = (color >> 16) & 0xff;
	if (bytes == 4)
		p[3] = (color >> 24) & 0xff;
}

static void splash_fillrect(struct fb_info *info, const struct fb_fillrect *rect)
{
	struct splashfb *sf = info->par;
	unsigned int bytes = sf->bpp >> 3;
	u32 color = splash_color(info, rect->color);
	unsigned int y, x;

	for (y = 0; y < rect->height; y++) {
		u8 *p = sf->screen + (rect->dy + y) * sf->stride +
			rect->dx * bytes;

		for (x = 0; x < rect->width; x++, p += bytes)
			splash_put_pixel(p, bytes, color);
	}
	splash_kick(sf);
}

static void splash_copyarea(struct fb_info *info, const struct fb_copyarea *area)
{
	struct splashfb *sf = info->par;
	unsigned int bytes = sf->bpp >> 3;
	unsigned int len = area->width * bytes;
	unsigned int y;

	if (area->dy <= area->sy) {
		for (y = 0; y < area->height; y++) {
			memmove(sf->screen + (area->dy + y) * sf->stride +
					area->dx * bytes,
				sf->screen + (area->sy + y) * sf->stride +
					area->sx * bytes, len);
		}
	} else {
		for (y = area->height; y-- > 0;) {
			memmove(sf->screen + (area->dy + y) * sf->stride +
					area->dx * bytes,
				sf->screen + (area->sy + y) * sf->stride +
					area->sx * bytes, len);
		}
	}
	splash_kick(sf);
}

/* 1bpp source (the console font) expanded to 24/32bpp pixels. */
static void splash_imageblit(struct fb_info *info, const struct fb_image *image)
{
	struct splashfb *sf = info->par;
	unsigned int bytes = sf->bpp >> 3;
	u32 fg = splash_color(info, image->fg_color);
	u32 bg = splash_color(info, image->bg_color);
	const u8 *src = image->data;
	unsigned int y, x;

	if (image->depth != 1)
		return;

	for (y = 0; y < image->height; y++) {
		u8 *p = sf->screen + (image->dy + y) * sf->stride +
			image->dx * bytes;
		u8 bits = 0;

		for (x = 0; x < image->width; x++, p += bytes) {
			if ((x & 7) == 0)
				bits = *src++;
			splash_put_pixel(p, bytes, (bits & 0x80) ? fg : bg);
			bits <<= 1;
		}
	}
	splash_kick(sf);
}

static int splash_check_var(struct fb_var_screeninfo *var, struct fb_info *info)
{
	struct splashfb *sf = info->par;

	if (var->xres != sf->w || var->yres != sf->h)
		return -EINVAL;

	var->xres_virtual = sf->w;
	var->yres_virtual = sf->h;
	var->xoffset = 0;
	var->yoffset = 0;
	var->bits_per_pixel = sf->bpp;
	var->grayscale = 0;
	var->red.offset = 16;
	var->red.length = 8;
	var->green.offset = 8;
	var->green.length = 8;
	var->blue.offset = 0;
	var->blue.length = 8;
	if (sf->bpp == 32) {
		var->transp.offset = 24;
		var->transp.length = 8;
	} else {
		var->transp.offset = 0;
		var->transp.length = 0;
	}
	var->nonstd = 0;
	var->activate = FB_ACTIVATE_NOW;
	var->vmode = FB_VMODE_NONINTERLACED;
	return 0;
}

static int splash_set_par(struct fb_info *info)
{
	struct splashfb *sf = info->par;

	info->fix.line_length = sf->stride;
	info->fix.smem_len = (unsigned long)sf->stride * sf->h;
	info->var.xres_virtual = sf->w;
	info->var.yres_virtual = sf->h;
	info->var.bits_per_pixel = sf->bpp;
	splash_kick(sf);
	return 0;
}

static int splash_pan_display(struct fb_var_screeninfo *var, struct fb_info *info)
{
	splash_kick(info->par);
	return 0;
}

static const struct fb_ops splash_ops = {
	.owner		= THIS_MODULE,
	.fb_check_var	= splash_check_var,
	.fb_set_par	= splash_set_par,
	.fb_pan_display	= splash_pan_display,
	.fb_fillrect	= splash_fillrect,
	.fb_copyarea	= splash_copyarea,
	.fb_imageblit	= splash_imageblit,
};

/* Read back what the bootloader programmed, if it still looks sane. */
static void splash_inherit_geometry(struct splashfb *sf)
{
	u32 size = readl_relaxed(sf->mdp + MDP_RGB0_SRC_SIZE);
	u32 stride = readl_relaxed(sf->mdp + MDP_RGB0_YSTRIDE);
	u32 addr = readl_relaxed(sf->mdp + MDP_RGB0_SRC0_ADDR);
	u32 fmt = readl_relaxed(sf->mdp + MDP_RGB0_SRC_FORMAT);

	pr_info("msm8916-splashfb: bootloader pipe size=%08x stride=%u addr=%08x fmt=%08x\n",
		size, stride, addr, fmt);

	if ((size & 0xffff) >= 200 && (size & 0xffff) <= 4096 &&
	    (size >> 16) >= 200 && (size >> 16) <= 4096 && stride) {
		unsigned int w = size & 0xffff;
		unsigned int bpp = (unsigned int)((unsigned long)stride * 8 / w);

		if ((bpp == 24 || bpp == 32) &&
		    stride >= (w * bpp / 8)) {
			sf->w = w;
			sf->h = size >> 16;
			sf->bpp = bpp;
			sf->stride = stride;
			pr_info("msm8916-splashfb: inherited %ux%u %ubpp stride %u\n",
				sf->w, sf->h, sf->bpp, sf->stride);
		}
	}

	if (addr >= 0x80000000 && addr < 0xc0000000) {
		sf->phys = addr & PAGE_MASK;
		pr_info("msm8916-splashfb: inherited framebuffer at %08lx\n",
			sf->phys);
	}
}

static int __init splashfb_init(void)
{
	struct fb_info *info;
	struct splashfb *sf;
	unsigned long size;
	int ret;

	info = framebuffer_alloc(sizeof(struct splashfb), NULL);
	if (!info) {
		pr_err("msm8916-splashfb: out of memory\n");
		return -ENOMEM;
	}
	sf = info->par;
	sf->info = info;

	sf->w = splash_width;
	sf->h = splash_height;
	sf->bpp = 24;
	sf->phys = splash_addr & PAGE_MASK;
	sf->stride = (sf->w * sf->bpp / 8 + 3) & ~3u;
	sf->running = false;

	sf->mdp = ioremap(MDSS_MDP_BASE, MDSS_MDP_SIZE);
	if (!sf->mdp) {
		pr_err("msm8916-splashfb: cannot map MDP registers\n");
		ret = -ENOMEM;
		goto err_free;
	}

	splash_inherit_geometry(sf);

	/* keep whatever padding the bootloader used, but never go below that */
	if (sf->stride < sf->w * sf->bpp / 8)
		sf->stride = (sf->w * sf->bpp / 8 + 3) & ~3u;
	size = (unsigned long)sf->stride * sf->h;

	sf->screen = (u8 *)ioremap_wc(sf->phys, PAGE_ALIGN(size));
	if (!sf->screen) {
		pr_err("msm8916-splashfb: cannot map framebuffer at %08lx\n",
		       sf->phys);
		ret = -ENOMEM;
		goto err_unmap_mdp;
	}

	info->screen_base = (char __iomem *)sf->screen;
	info->screen_size = size;
	info->fbops = &splash_ops;
	info->flags = 0;
	info->pseudo_palette = sf->palette;

	strscpy(info->fix.id, "msm8916-splash", sizeof(info->fix.id));
	info->fix.smem_start = sf->phys;
	info->fix.smem_len = size;
	info->fix.type = FB_TYPE_PACKED_PIXELS;
	info->fix.visual = FB_VISUAL_TRUECOLOR;
	info->fix.line_length = sf->stride;
	info->fix.accel = FB_ACCEL_NONE;

	info->var.xres = sf->w;
	info->var.yres = sf->h;
	info->var.xres_virtual = sf->w;
	info->var.yres_virtual = sf->h;
	info->var.xoffset = 0;
	info->var.yoffset = 0;
	info->var.bits_per_pixel = sf->bpp;
	info->var.red.offset = 16;
	info->var.red.length = 8;
	info->var.green.offset = 8;
	info->var.green.length = 8;
	info->var.blue.offset = 0;
	info->var.blue.length = 8;
	if (sf->bpp == 32) {
		info->var.transp.offset = 24;
		info->var.transp.length = 8;
	}
	info->var.vmode = FB_VMODE_NONINTERLACED;

	splash_priv = sf;

	ret = register_framebuffer(info);
	if (ret) {
		pr_err("msm8916-splashfb: register_framebuffer failed: %d\n", ret);
		goto err_unmap_fb;
	}

	sf->running = true;

	if (splash_refresh_ms) {
		timer_setup(&sf->timer, splash_timer_fn, 0);
		mod_timer(&sf->timer,
			  jiffies + msecs_to_jiffies(splash_refresh_ms));
	}

	pr_info("msm8916-splashfb: fb0 ready, %ux%u %ubpp, phys %08lx, autorefresh %u ms\n",
		sf->w, sf->h, sf->bpp, sf->phys, splash_refresh_ms);
	return 0;

err_unmap_fb:
	iounmap(sf->screen);
err_unmap_mdp:
	iounmap(sf->mdp);
err_free:
	framebuffer_release(info);
	return ret;
}

/*
 * device_initcall: run after the driver core and fbcon are ready but early
 * enough that kernel messages printed from now on land on the panel.
 */
device_initcall(splashfb_init);

MODULE_DESCRIPTION("MSM8916 bootloader framebuffer takeover driver");
MODULE_LICENSE("GPL");

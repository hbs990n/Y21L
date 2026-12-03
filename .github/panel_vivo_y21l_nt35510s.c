// SPDX-License-Identifier: GPL-2.0-only
/*
 * vivo Y21L (PD1419) 面板驱动：Novatek NT35510s FW VGA command mode DSI
 *
 * 由原厂 DTB 节点 qcom,mdss_dsi_nt35510s_fwvga_cmd 直接翻译：
 *   480x854@60Hz, RGB888, 2 lane, dsi_cmd_mode
 * htotal=702 vtotal=892 pclk=37571040
 *
 * 参数来源：/mnt/p3/SO/PJ/y23l/boot_extract/dts_dec/e000_pce_v1_s0.dtb.dts
 *
 * v39: 改为 video sync-pulse 模式（原厂 dsi_cmd_mode 在主线无 TE 时
 *      MDP 提交永远等不到 PP_DONE），并加 WB39 探针（电压 + DCS 回读）
 * v40: 接入 pwm-backlight（pm8916 LPG ch0 -> MPP4 -> TPS61163），
 *      .enable/.disable 显式开关背光，并打印 WB40 背光探针。
 * v46: 回到 video mode，但按 lk1st(lk2nd) 实测能点亮的配置精确对齐：
 *      b1 的 DSIM 位（0xec|0x10=0xfc，注释原文 "Enable video mode on DSI"）、
 *      burst + PULSE_MODE_HSA_HE（LK hsync_pulse=1 / traffic_mode=2），
 *      并去掉 LK 初始化表里没有的 bd 01 6c 1d 1d 00。
 * v47: 初始化命令的包类型改为 DCS 长写（0x39），与 LK 完全一致。
 *      LK 生成的命令表每条的 dtype 都是 0x39（DCS long write），而本驱动此前
 *      用 mipi_dsi_generic_write_seq_multi（generic 0x29）。NT35510s 的 b1
 *      (DSIM 控制) 是 DCS 命令，若只认 DCS 包，generic 写被忽略 -> 面板不进
 *      video mode -> DSI 链路全绿但黑屏。另加 b1/0x0a 回读日志用于验证。
 * v50: 数字链路已证明健康（v49 四色提交全部成功、kmsg 零显示错误），断点
 *      缩小到 DSI PHY / 面板接收。本版做两件判别性事情：
 *      1) 周期性（2s×300）回读面板状态：0x0A RDDPM、0x0E RDDSM、
 *         0x0F RDDSDR（自诊断：bit7 DSI 错 / bit6 D-PHY 错 / bit5 协议错）。
 *         视频流期间回读必须临时置 LPM 标志（mipi_dsi_device_transfer
 *         按 dsi->mode_flags 给消息打 MIPI_DSI_MSG_USE_LPM）。
 *      2) 模块参数 tpg=1 时调用 msm_dsi_host_test_pattern_en()，让 DSI
 *         控制器自己输出棋盘格（绕过 MDP 像素通路），用于区分
 *         "MDP->DSI 内容通路问题" 与 "PHY/面板问题"。
 *         运行时开关：w /sys/module/<KBUILD_MODNAME>/parameters/tpg 1|0
 *
 * v51: v50 首次拿到面板视角数据，暴露出两个硬问题：
 *      1) 0x29 display on 发晚了：原厂 DTB on-command-state=dsi_lp_mode，
 *         0x11->120ms->0x29 全在 LP 里发；本驱动 v46 起先清 LPM 再发 0x29。
 *         v50 实测 RDDPM=0x98（bit2 display on = 0，面板一直是 display off），
 *         与 vendor/LK 的 0x9C 差这一位。v51 把 0x29 移回 LP 内并立即回读。
 *      2) DSI 寄存器偏移差 4：6G 主机 probe 时 ctrl_base += cfg->io_offset
 *         （=4），0x0 是 6G_HW_VERSION、CTRL 在 0x4；本驱动 ioremap 原始基址，
 *         所以 TPG 等寄存器必须 +4。v50 按 xml 原始偏移读，全部读到 0。
 *      另加 RDID(0x04) 识别面板 IC，以及 tick0 一次 DSI 控制块整块 dump
 *      （物理 0x0~0x1f8），用于在设备上直接验证偏移与 video 引擎状态。
 *
 * v52: v51 实测：RDDPM=0x9c（display on 已置位）、DSI 链路全绿（PLL 锁、
 *      lane HS、MDP 提交零错误），但屏幕是静止雪花、MDP 渲染/TPG 都不改色，
 *      而 LK fastboot 在同一面板上正常出图。根因定位到 DSI6G 视频时序的
 *      双缓冲：8916/8939（HW rev>=103）时序寄存器是双缓冲的，LK 末尾置
 *      TIMING_DB_MODE=1、写完再 TIMING_FLUSH=1 才锁存进活动时序发生器；
 *      主线 msm dsi 寄存器表里没有这两个寄存器，从不 flush -> 活动时序停在
 *      复位值 -> 引擎组不出合法帧 -> 面板收不到画面（雪花），而 PLL/lane/
 *      MDP PP_DONE 都不依赖 DSI 时序所以全绿。v52 在 enable()（DSI 已上电、
 *      面板已初始化）里：置 DB_MODE -> 用主线已算好、与 MDP 一致的时序重写
 *      影子寄存器 -> FLUSH -> 关再开 CTRL 视频位重启引擎；并用循环寄存器
 *      dump 的 0x24/0x28/0x2c 与 0x1e4/0x1e8 对照锁存前后。
 *      另加 action 参数做一次性诊断（清 RDDSDR 看错误是否持续 / 读 MCS ID）。
 */

#include <linux/backlight.h>
#include <linux/delay.h>
#include <linux/gpio/consumer.h>
#include <linux/io.h>
#include <linux/mod_devicetable.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/regulator/consumer.h>
#include <linux/workqueue.h>

#include <drm/drm_mipi_dsi.h>
#include <drm/drm_modes.h>
#include <drm/drm_panel.h>
#include <drm/drm_probe_helper.h>

struct vivo_y21l {
	struct drm_panel panel;
	struct mipi_dsi_device *dsi;
	struct regulator *vdd;
	struct regulator *vddio;
	struct gpio_desc *reset_gpio;
	bool prepared;
	/* v48: 内核侧寄存器 dump（ioremap，规避 /dev/mem 读 MDSS 挂死） */
	void __iomem *mdp;
	void __iomem *dsi_regs;
	struct delayed_work dbg_work;
	/* v50 */
	unsigned int dbg_tick;
	bool tpg_on;
};

#define Y21L_MDP_PHYS	0x01a01000u
#define Y21L_MDP_SIZE	0x89000u
#define Y21L_DSI_PHYS	0x01a98000u
#define Y21L_DSI_SIZE	0x1000u

/* v51: msm8916 是 DSI6G，0x0 是 6G_HW_VERSION，其余寄存器整体 +4
 * （主线 probe 里 ctrl_base += cfg->io_offset 做的就是这个）。
 * 本驱动 ioremap 的是物理基址，所以直接读写要自己 +4。 */
#define Y21L_DSI_REG_SHIFT	4
#define Y21L_DSI_TPG_CTRL	(0x158 + Y21L_DSI_REG_SHIFT)
#define Y21L_DSI_TPG_INIT_VAL	(0x160 + Y21L_DSI_REG_SHIFT)
#define Y21L_DSI_TPG_MAIN_CTRL	(0x198 + Y21L_DSI_REG_SHIFT)
#define Y21L_DSI_TPG_VIDEO_CFG	(0x1a0 + Y21L_DSI_REG_SHIFT)

/* v52: 物理偏移寄存器（与 LK platform/msm8916/include/platform/iomap.h
 * 完全一致，这些值已经含 +4 偏移，直接加到物理基址上用，不要再 +4）。
 *
 * 关键差异：DSI6G 的视频时序寄存器在 8916/8939（HW rev >= 103）上是
 * 双缓冲的，必须置 TIMING_DB_MODE=1 把新时序写进影子寄存器、再写
 * TIMING_FLUSH=1 才真正锁存到正在跑的活动时序发生器。LK 末尾有这两步，
 * 主线 msm dsi 寄存器表里根本没有这俩寄存器，所以从没 flush 过 ->
 * 活动时序保持复位值 -> 引擎组不出合法帧 -> 面板收不到画面（静态雪花），
 * 而 PLL/lane/MDP PP_DONE 全部正常（它们不依赖 DSI 时序）。
 * 这些偏移是 LK ctl_base 物理偏移；本驱动 dsi_regs 也是物理基址。 */
#define Y21L_DSI_CTRL_PHYS	0x004
#define Y21L_DSI_VID_CFG0_PHYS	0x010
#define Y21L_DSI_ACTIVE_H_PHYS	0x024
#define Y21L_DSI_ACTIVE_V_PHYS	0x028
#define Y21L_DSI_TOTAL_PHYS	0x02c
#define Y21L_DSI_HSYNC_PHYS	0x030
#define Y21L_DSI_VSYNC_HPOS_PHYS 0x034
#define Y21L_DSI_VSYNC_VPOS_PHYS 0x038
#define Y21L_DSI_LANE_STATUS_PHYS 0x0a8
#define Y21L_DSI_HS_TIMER_PHYS	0x0bc
#define Y21L_DSI_MISR_VIDEO_PHYS 0x0a4
#define Y21L_DSI_ERR_INT_MASK0_PHYS 0x10c
#define Y21L_DSI_INT_CTRL_PHYS	0x110
#define Y21L_DSI_CLK_CTRL_PHYS	0x11c
#define Y21L_DSI_CLK_STATUS_PHYS 0x120
#define Y21L_DSI_TIMING_FLUSH_PHYS 0x1e4
#define Y21L_DSI_TIMING_DB_MODE_PHYS 0x1e8

/* v50: 1 = DSI 控制器输出棋盘格测试图案（绕过 MDP），0 = 正常像素流。
 * 运行时可通过 /sys/module/<KBUILD_MODNAME>/parameters/tpg 切换。 */
static int tpg_enable;
module_param_named(tpg, tpg_enable, int, 0644);
MODULE_PARM_DESC(tpg, "DSI controller test pattern: 0=off, 1=checkerboard");

/* v52: 1 = enable() 时执行 DSI 时序双缓冲 flush + 视频引擎重启（本版候选修复）。
 * 这是 8916/8939 DSI6G 上主线缺失、而 LK 必做的一步。可运行时关掉做对照。 */
static int flushfix = 1;
module_param_named(flushfix, flushfix, int, 0644);
MODULE_PARM_DESC(flushfix, "DSI timing DB flush + video restart in enable: 0/1");

/* v52: 运行时诊断动作，写一次执行一次（在 dbg_work 里）：
 *   1 = 清 RDDSDR(0x0F 写 0x00) 后延迟重读（判断错误是历史锁存还是持续发生）
 *   3 = 读 NT35510 MCS ID 0xDA/0xDB/0xDC（识别面板变体）
 *   4 = 手工再做一次 flush+restart（不重启内核重跑候选修复）
 *   5 = 只重启视频引擎（不动 DB/FLUSH，用来拆解 flush 与 restart 各自的作用）
 * 例：w /sys/module/<mod>/parameters/action 1 */
static int dbg_action;
module_param_named(action, dbg_action, int, 0644);
MODULE_PARM_DESC(action, "one-shot diag action: 1=clear RDDSDR, 3=read MCS IDs, 4=flush+restart, 5=restart only");

/* dsi.h 里声明、未 EXPORT_SYMBOL；面板驱动与 DRM_MSM 同为内建，链接期解析。 */
extern void msm_dsi_host_test_pattern_en(struct mipi_dsi_host *host);

static inline struct vivo_y21l *to_vivo_y21l(struct drm_panel *panel)
{
	return container_of_const(panel, struct vivo_y21l, panel);
}

static void vivo_y21l_reset(struct vivo_y21l *ctx)
{
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	usleep_range(20000, 21000);
	gpiod_set_value_cansleep(ctx->reset_gpio, 0);
	usleep_range(20000, 21000);
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	usleep_range(20000, 21000);
}

static int vivo_y21l_on(struct vivo_y21l *ctx)
{
	struct mipi_dsi_multi_context dsi_ctx = { .dsi = ctx->dsi };

	ctx->dsi->mode_flags |= MIPI_DSI_MODE_LPM;

	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xff, 0xaa, 0x55, 0xa5, 0x80);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x6f, 0x02);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xf2, 0x08);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x6f, 0x07);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xf7, 0x28);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xff, 0xaa, 0x55, 0xa5, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x01);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb6, 0x34, 0x44, 0x44);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb0, 0x00, 0x0f, 0x0f);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb7, 0x24, 0x34, 0x34);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb1, 0x00, 0x0f, 0x0f);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb8, 0x05, 0x34, 0x34);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xbf, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb2, 0x03, 0x00, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb9, 0x24, 0x34, 0x34);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb3, 0x05, 0x05, 0x05);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xba, 0x14, 0x14, 0x14);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb5, 0x0c, 0x08, 0x08);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xbc, 0x00, 0x60, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xbd, 0x00, 0x60, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xbe, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xd1, 0x00, 0x69, 0x00, 0x8b, 0x00, 0xb2, 0x00, 0xd5, 0x00, 0xe7, 0x01, 0x07, 0x01, 0x20, 0x01, 0x4f, 0x01, 0x77, 0x01, 0xac, 0x01, 0xd8, 0x02, 0x20, 0x02, 0x5a, 0x02, 0x5c, 0x02, 0x90, 0x02, 0xc8, 0x02, 0xeb, 0x03, 0x17, 0x03, 0x32, 0x03, 0x79, 0x03, 0x9c, 0x03, 0xc0, 0x03, 0xd2, 0x03, 0xe4, 0x03, 0xf6, 0x03, 0xff);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xd2, 0x01, 0x5c, 0x01, 0x61, 0x01, 0x69, 0x01, 0x73, 0x01, 0x79, 0x01, 0x86, 0x01, 0x91, 0x01, 0xa9, 0x01, 0xc1, 0x01, 0xe5, 0x02, 0x05, 0x02, 0x3e, 0x02, 0x70, 0x02, 0x72, 0x02, 0xa1, 0x02, 0xd8, 0x02, 0xfb, 0x03, 0x2a, 0x03, 0x49, 0x03, 0x88, 0x03, 0xa7, 0x03, 0xc7, 0x03, 0xd7, 0x03, 0xe7, 0x03, 0xf7, 0x03, 0xff);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xd3, 0x01, 0x30, 0x01, 0x36, 0x01, 0x40, 0x01, 0x4c, 0x01, 0x54, 0x01, 0x63, 0x01, 0x70, 0x01, 0x8c, 0x01, 0xa8, 0x01, 0xd1, 0x01, 0xf5, 0x02, 0x34, 0x02, 0x69, 0x02, 0x6b, 0x02, 0x9c, 0x02, 0xd5, 0x02, 0xfa, 0x03, 0x2e, 0x03, 0x56, 0x03, 0x90, 0x03, 0xad, 0x03, 0xca, 0x03, 0xd9, 0x03, 0xe8, 0x03, 0xf7, 0x03, 0xff);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xd4, 0x00, 0x69, 0x00, 0x8b, 0x00, 0xb2, 0x00, 0xd5, 0x00, 0xe7, 0x01, 0x07, 0x01, 0x20, 0x01, 0x4f, 0x01, 0x77, 0x01, 0xac, 0x01, 0xd8, 0x02, 0x20, 0x02, 0x5a, 0x02, 0x5c, 0x02, 0x90, 0x02, 0xc8, 0x02, 0xeb, 0x03, 0x17, 0x03, 0x32, 0x03, 0x79, 0x03, 0x9c, 0x03, 0xc0, 0x03, 0xd2, 0x03, 0xe4, 0x03, 0xf6, 0x03, 0xff);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xd5, 0x01, 0x5c, 0x01, 0x61, 0x01, 0x69, 0x01, 0x73, 0x01, 0x79, 0x01, 0x86, 0x01, 0x91, 0x01, 0xa9, 0x01, 0xc1, 0x01, 0xe5, 0x02, 0x05, 0x02, 0x3e, 0x02, 0x70, 0x02, 0x72, 0x02, 0xa1, 0x02, 0xd8, 0x02, 0xfb, 0x03, 0x2a, 0x03, 0x49, 0x03, 0x88, 0x03, 0xa7, 0x03, 0xc7, 0x03, 0xd7, 0x03, 0xe7, 0x03, 0xf7, 0x03, 0xff);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xd6, 0x01, 0x30, 0x01, 0x36, 0x01, 0x40, 0x01, 0x4c, 0x01, 0x54, 0x01, 0x63, 0x01, 0x70, 0x01, 0x8c, 0x01, 0xa8, 0x01, 0xd1, 0x01, 0xf5, 0x02, 0x34, 0x02, 0x69, 0x02, 0x6b, 0x02, 0x9c, 0x02, 0xd5, 0x02, 0xfa, 0x03, 0x2e, 0x03, 0x56, 0x03, 0x90, 0x03, 0xad, 0x03, 0xca, 0x03, 0xd9, 0x03, 0xe8, 0x03, 0xf7, 0x03, 0xff);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x00);
	/* v46: DSIM 位；LK 原注释 "Enable video mode on DSI"，0xec|0x10 = 0xfc */
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb1, 0xfc, 0x00);
	/* v47: 回读 b1，验证 DCS 包是否被面板执行（0xfc 说明 video mode 位生效） */
	{
		u8 b1 = 0;
		int r = mipi_dsi_dcs_read(ctx->dsi, 0xb1, &b1, 1);
		dev_info(&ctx->dsi->dev, "WB47 read b1 ret=%d val=%#x\n", r, b1);
	}
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb5, 0x6b);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb6, 0x05);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb7, 0x00, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb8, 0x01, 0x07, 0x07, 0x07);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xbc, 0x00, 0x00, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xc9, 0xc0, 0x02, 0x50, 0x90, 0x50);
	mipi_dsi_dcs_exit_sleep_mode_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 120);
	/* v51: 原厂 on-command-state = dsi_lp_mode，0x11 -> 120ms -> 0x29 -> 20ms
	 * 整段都在 LP 里发（LK 生成表同样 0x29 紧跟 0x11）。v46 起把 LPM 提前
	 * 清掉，v50 实测面板 RDDPM bit2 一直是 0（display off），v51 改回来。 */
	mipi_dsi_dcs_set_display_on_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 20);
	{
		u8 pm = 0, id[3] = { 0 };
		int rp = mipi_dsi_dcs_read(ctx->dsi, 0x0a, &pm, 1);
		int ri = mipi_dsi_dcs_read(ctx->dsi, 0x04, id, 3);

		dev_info(&ctx->dsi->dev, "WB51 post-on RDDPM r=%d v=%#x (bit2=%u)\n",
			 rp, pm, !!(pm & 0x04));
		dev_info(&ctx->dsi->dev, "WB51 RDID r=%d id=%02x %02x %02x\n",
			 ri, id[0], id[1], id[2]);
	}
	/* 初始化命令发完，视频像素流走 HS */
	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;

	dev_info(&ctx->dsi->dev, "WB40 panel.on: dcs_accum_err=%d mode_flags=0x%lx\n",
		 dsi_ctx.accum_err, ctx->dsi->mode_flags);

	return dsi_ctx.accum_err;
}

static int vivo_y21l_off(struct vivo_y21l *ctx)
{
	struct mipi_dsi_multi_context dsi_ctx = { .dsi = ctx->dsi };

	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;

	mipi_dsi_dcs_set_display_off_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 50);
	mipi_dsi_dcs_enter_sleep_mode_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 120);

	return dsi_ctx.accum_err;
}

static int vivo_y21l_prepare(struct drm_panel *panel)
{
	struct vivo_y21l *ctx = to_vivo_y21l(panel);
	struct device *dev = &ctx->dsi->dev;
	int ret;

	if (ctx->prepared)
		return 0;

	ret = regulator_enable(ctx->vdd);
	if (ret < 0) {
		dev_err(dev, "Failed to enable vdd supply: %d\n", ret);
		return ret;
	}

	usleep_range(5000, 6000);

	ret = regulator_enable(ctx->vddio);
	if (ret < 0) {
		dev_err(dev, "Failed to enable vddio supply: %d\n", ret);
		regulator_disable(ctx->vdd);
		return ret;
	}

	usleep_range(5000, 6000);

	vivo_y21l_reset(ctx);

	ret = vivo_y21l_on(ctx);
	if (ret < 0) {
		dev_err(dev, "Failed to initialize panel: %d\n", ret);
		gpiod_set_value_cansleep(ctx->reset_gpio, 1);
		regulator_disable(ctx->vddio);
		regulator_disable(ctx->vdd);
		return ret;
	}

	dev_info(dev, "WB39 prepare ok: vdd=%d vddio=%d\n",
		 regulator_get_voltage(ctx->vdd), regulator_get_voltage(ctx->vddio));

	{
		u8 pm = 0;
		int r = mipi_dsi_dcs_read(ctx->dsi, 0x0a /* get_power_mode */,
					  &pm, 1);
		dev_info(dev, "WB39 dcs read GET_POWER_MODE ret=%d val=%#x\n",
			 r, pm);
	}

	ctx->prepared = true;

	return 0;
}

static int vivo_y21l_unprepare(struct drm_panel *panel)
{
	struct vivo_y21l *ctx = to_vivo_y21l(panel);

	if (!ctx->prepared)
		return 0;

	vivo_y21l_off(ctx);
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	regulator_disable(ctx->vddio);
	regulator_disable(ctx->vdd);
	ctx->prepared = false;

	return 0;
}

static const struct drm_display_mode vivo_y21l_mode;

static void vivo_y21l_dsi_log(struct vivo_y21l *ctx, const char *tag)
{
	struct device *dev = &ctx->dsi->dev;
	void __iomem *d = ctx->dsi_regs;

	if (!d)
		return;
	dev_info(dev, "WB52 %s ctrl=%#x db=%#x flush=%#x act_h=%#x act_v=%#x "
		 "tot=%#x hsync=%#x vpos=%#x vidcfg=%#x clkst=%#x lane=%#x\n",
		 tag,
		 readl(d + Y21L_DSI_CTRL_PHYS),
		 readl(d + Y21L_DSI_TIMING_DB_MODE_PHYS),
		 readl(d + Y21L_DSI_TIMING_FLUSH_PHYS),
		 readl(d + Y21L_DSI_ACTIVE_H_PHYS),
		 readl(d + Y21L_DSI_ACTIVE_V_PHYS),
		 readl(d + Y21L_DSI_TOTAL_PHYS),
		 readl(d + Y21L_DSI_HSYNC_PHYS),
		 readl(d + Y21L_DSI_VSYNC_VPOS_PHYS),
		 readl(d + Y21L_DSI_VID_CFG0_PHYS),
		 readl(d + Y21L_DSI_CLK_STATUS_PHYS),
		 readl(d + Y21L_DSI_LANE_STATUS_PHYS));
}

/* DSI6G 双缓冲时序：置 DB_MODE -> 把当前（MDP 一致）时序重写进影子 ->
 * FLUSH 锁存 -> 重启视频引擎，让面板在初始化完成后收到第一帧。
 * 注意：这里重写的是主线已经算好、与 MDP5 时序一致的值，不套 LK 数值
 * （LK 的 ACTIVE/TOTAL 参数化方式与主线 htotal/vtotal 不同，直接照搬会
 * 与 MDP 输出行宽不匹配）。 */
static void vivo_y21l_dsi_flush_restart(struct vivo_y21l *ctx)
{
	struct device *dev = &ctx->dsi->dev;
	void __iomem *d = ctx->dsi_regs;
	u32 ctrl, ah, av, tot, hs, hp, vp;

	if (!d)
		return;

	vivo_y21l_dsi_log(ctx, "pre-fix");

	ah = readl(d + Y21L_DSI_ACTIVE_H_PHYS);
	av = readl(d + Y21L_DSI_ACTIVE_V_PHYS);
	tot = readl(d + Y21L_DSI_TOTAL_PHYS);
	hs = readl(d + Y21L_DSI_HSYNC_PHYS);
	hp = readl(d + Y21L_DSI_VSYNC_HPOS_PHYS);
	vp = readl(d + Y21L_DSI_VSYNC_VPOS_PHYS);

	writel(1, d + Y21L_DSI_TIMING_DB_MODE_PHYS);
	writel(ah, d + Y21L_DSI_ACTIVE_H_PHYS);
	writel(av, d + Y21L_DSI_ACTIVE_V_PHYS);
	writel(tot, d + Y21L_DSI_TOTAL_PHYS);
	writel(hs, d + Y21L_DSI_HSYNC_PHYS);
	writel(hp, d + Y21L_DSI_VSYNC_HPOS_PHYS);
	writel(vp, d + Y21L_DSI_VSYNC_VPOS_PHYS);
	writel(1, d + Y21L_DSI_TIMING_FLUSH_PHYS);
	/* 读回保证 write 到达，再动 CTRL */
	(void)readl(d + Y21L_DSI_TIMING_FLUSH_PHYS);

	ctrl = readl(d + Y21L_DSI_CTRL_PHYS);
	writel(ctrl & ~(1u << 1), d + Y21L_DSI_CTRL_PHYS);	/* video off */
	udelay(1000);
	writel(ctrl, d + Y21L_DSI_CTRL_PHYS);			/* video on */

	dev_info(dev, "WB52 flush+restart done: ctrl %#x ah=%#x av=%#x tot=%#x "
		 "hs=%#x vp=%#x\n", ctrl, ah, av, tot, hs, vp);
	vivo_y21l_dsi_log(ctx, "post-fix");
}

/* 只重启视频引擎，不碰 DB/FLUSH，用来单独验证 restart 的效果 */
static void vivo_y21l_dsi_restart_only(struct vivo_y21l *ctx)
{
	void __iomem *d = ctx->dsi_regs;
	u32 ctrl;

	if (!d)
		return;
	vivo_y21l_dsi_log(ctx, "pre-restart");
	ctrl = readl(d + Y21L_DSI_CTRL_PHYS);
	writel(ctrl & ~(1u << 1), d + Y21L_DSI_CTRL_PHYS);
	udelay(1000);
	writel(ctrl, d + Y21L_DSI_CTRL_PHYS);
	vivo_y21l_dsi_log(ctx, "post-restart");
}

/* v40: 显式开关背光（不依赖 drm_panel 核心的自动开关） */
static int vivo_y21l_enable(struct drm_panel *panel)
{
	struct vivo_y21l *ctx = to_vivo_y21l(panel);
	struct backlight_device *bd = ctx->panel.backlight;
	int ret = 0;

	/* v50: 300ms 后开始周期性回读（2s x 300 次），tick 0 仍做 v48/v49 寄存器 dump */
	ctx->dbg_tick = 0;
	schedule_delayed_work(&ctx->dbg_work, msecs_to_jiffies(300));

	/* v52: 关键修复 —— DSI6G 时序双缓冲 flush + 初始化完成后重启视频引擎。
	 * 此时 DSI 已由 bridge pre_enable 上电并在跑，但活动时序从未 flush，
	 * 面板也刚初始化完，这里把时序锁存并重新起流。 */
	if (flushfix) {
		vivo_y21l_dsi_flush_restart(ctx);
		dev_info(&ctx->dsi->dev, "WB40 panel.enable: flushfix applied\n");
	}

	if (!bd) {
		dev_warn(&ctx->dsi->dev, "WB40 backlight MISSING (dts 没连上)\n");
		return 0;
	}

	bd->props.brightness = bd->props.max_brightness;
	ret = backlight_update_status(bd);
	dev_info(&ctx->dsi->dev, "WB40 backlight on: max=%d bright=%d ret=%d\n",
		 bd->props.max_brightness, bd->props.brightness, ret);

	return 0;
}

static int vivo_y21l_disable(struct drm_panel *panel)
{
	struct vivo_y21l *ctx = to_vivo_y21l(panel);
	struct backlight_device *bd = ctx->panel.backlight;

	if (bd) {
		bd->props.brightness = 0;
		backlight_update_status(bd);
	}

	ctx->tpg_on = false;

	return 0;
}

static int vivo_y21l_get_modes(struct drm_panel *panel,
			       struct drm_connector *connector)
{
	struct drm_display_mode *mode;

	mode = drm_mode_duplicate(connector->dev, &vivo_y21l_mode);
	if (!mode)
		return -ENOMEM;

	drm_mode_set_name(mode);
	mode->type = DRM_MODE_TYPE_DRIVER | DRM_MODE_TYPE_PREFERRED;
	connector->display_info.width_mm = 62;
	connector->display_info.height_mm = 110;
	drm_mode_probed_add(connector, mode);

	return 1;
}

static const struct drm_panel_funcs vivo_y21l_panel_funcs = {
	.prepare = vivo_y21l_prepare,
	.unprepare = vivo_y21l_unprepare,
	.enable = vivo_y21l_enable,
	.disable = vivo_y21l_disable,
	.get_modes = vivo_y21l_get_modes,
};

static const struct drm_display_mode vivo_y21l_mode = {
	.clock = 37571,
	.hdisplay = 480,
	.hsync_start = 480 + 76,
	.hsync_end = 480 + 76 + 70,
	.htotal = 702,
	.vdisplay = 854,
	.vsync_start = 854 + 6,
	.vsync_end = 854 + 6 + 5,
	.vtotal = 892,
	.type = DRM_MODE_TYPE_DRIVER | DRM_MODE_TYPE_PREFERRED,
};

static void vivo_y21l_dump(struct vivo_y21l *ctx, const char *tag)
{
	struct device *dev = &ctx->dsi->dev;
	void __iomem *m = ctx->mdp;
	int i;
	static const struct { const char *n; unsigned int off; } pp[] = {
		{ "VIG0", 0x04000 }, { "RGB0", 0x14000 },
		{ "RGB1", 0x16000 }, { "DMA0", 0x24000 },
	};

	if (!m) {
		dev_info(dev, "WB49 %s no mdp iomem\n", tag);
		return;
	}
	/* v49: INTF1 寄存器块读会卡死总线（只写块），不再读取。
	 * DSI 侧寄存器可由 debugfs dri/0/kms 安全 dump（已验证）。 */
	dev_info(dev, "WB49 %s MDP ifsel=%#x ctlop=%#x layer0=%#x layer1=%#x "
		 "intren=%#x intrst=%#x\n",
		 tag, readl(m + 0x004), readl(m + 0x1014), readl(m + 0x1000),
		 readl(m + 0x1004), readl(m + 0x010), readl(m + 0x014));
	dev_info(dev, "WB49 %s LM0 blend=%#x outsz=%#x\n",
		 tag, readl(m + 0x44000), readl(m + 0x44004));
	for (i = 0; i < 4; i++)
		dev_info(dev, "WB49 %s %s ssz=%#x isz=%#x osz=%#x addr=%#x cur=%#x "
			 "stride=%#x fmt=%#x op=%#x fetch=%#x\n",
			 tag, pp[i].n,
			 readl(m + pp[i].off + 0x000), readl(m + pp[i].off + 0x004),
			 readl(m + pp[i].off + 0x00c), readl(m + pp[i].off + 0x014),
			 readl(m + pp[i].off + 0x0a4), readl(m + pp[i].off + 0x024),
			 readl(m + pp[i].off + 0x030), readl(m + pp[i].off + 0x038),
			 readl(m + pp[i].off + 0x048));
}

static void vivo_y21l_dbg_work(struct work_struct *work)
{
	struct vivo_y21l *ctx = container_of(to_delayed_work(work),
					     struct vivo_y21l, dbg_work);
	struct device *dev = &ctx->dsi->dev;
	unsigned int tick = ctx->dbg_tick;
	unsigned long saved;
	u8 pm = 0, dsm = 0, dsdr = 0;
	int rpm, rsm, rsdr;

	if (!ctx->prepared)
		return;

	/* v50: 视频流已启动，命令通道回读要临时进 LPM */
	saved = ctx->dsi->mode_flags;
	ctx->dsi->mode_flags = saved | MIPI_DSI_MODE_LPM;
	rpm = mipi_dsi_dcs_read(ctx->dsi, 0x0a, &pm, 1);
	rsm = mipi_dsi_dcs_read(ctx->dsi, 0x0e, &dsm, 1);
	rsdr = mipi_dsi_dcs_read(ctx->dsi, 0x0f, &dsdr, 1);
	if (tick == 0) {
		u8 madctl = 0, colmod = 0, dim = 0;
		int rb = mipi_dsi_dcs_read(ctx->dsi, 0x0b, &madctl, 1);
		int rc = mipi_dsi_dcs_read(ctx->dsi, 0x0c, &colmod, 1);
		int rd = mipi_dsi_dcs_read(ctx->dsi, 0x0d, &dim, 1);

		dev_info(dev, "WB51 panel cfg MADCTL r=%d v=%#x COLMOD r=%d v=%#x "
			 "IMGMODE r=%d v=%#x\n", rb, madctl, rc, colmod, rd, dim);
	}
	ctx->dsi->mode_flags = saved;

	/* RDDSDR: bit7 DSI 错 / bit6 D-PHY 错 / bit5 协议错，全 0 = 面板未见链路错误 */
	dev_info(dev, "WB51 tick=%u RDDPM r=%d v=%#x RDDSM r=%d v=%#x "
		 "RDDSDR r=%d v=%#x tpg=%d\n",
		 tick, rpm, pm, rsm, dsm, rsdr, dsdr, tpg_enable);

	/* v52: 一次性诊断动作（向 action 参数写一次即执行一次） */
	if (dbg_action) {
		unsigned int act = dbg_action;

		dbg_action = 0;
		if (act == 1 || act == 3) {
			u8 a = 0, b = 0, c = 0;
			int ra, rb, rc, rw;

			ctx->dsi->mode_flags = saved | MIPI_DSI_MODE_LPM;
			if (act == 1) {
				/* 先读当前锁存值，写 0x00 清错，100ms 后重读：
				 * 仍为 0 = 错误是历史锁存（初始化期）；又变非 0 = 持续发生。 */
				ra = mipi_dsi_dcs_read(ctx->dsi, 0x0f, &a, 1);
				rw = mipi_dsi_dcs_write(ctx->dsi, 0x0f, &b, 1);
				msleep(100);
				rc = mipi_dsi_dcs_read(ctx->dsi, 0x0f, &c, 1);
				dev_info(dev, "WB52 act1 RDDSDR pre r=%d v=%#x, clr wr=%d, "
					 "post r=%d v=%#x\n", ra, a, rw, rc, c);
			} else {
				ra = mipi_dsi_dcs_read(ctx->dsi, 0xda, &a, 1);
				rb = mipi_dsi_dcs_read(ctx->dsi, 0xdb, &b, 1);
				rc = mipi_dsi_dcs_read(ctx->dsi, 0xdc, &c, 1);
				dev_info(dev, "WB52 act3 MCS ID da r=%d v=%#x, db r=%d "
					 "v=%#x, dc r=%d v=%#x\n", ra, a, rb, b, rc, c);
			}
			ctx->dsi->mode_flags = saved;
		} else if (act == 4) {
			vivo_y21l_dsi_flush_restart(ctx);
		} else if (act == 5) {
			vivo_y21l_dsi_restart_only(ctx);
		}
	}

	if (tick == 0) {
		vivo_y21l_dump(ctx, "a");
		/* v51: 物理 0x0~0x1f8 整块 dump。主线 ctrl_base 是 ioremap+4，
		 * 所以这里 CTRL(相对0x0) 应出现在 0x4；用来在设备上直接验证偏移。 */
		if (ctx->dsi_regs) {
			int off;

			for (off = 0; off <= 0x1f8; off += 0x20) {
				dev_info(dev, "WB51 dsi %03x: %08x %08x %08x %08x "
					 "%08x %08x %08x %08x\n", off,
					 readl(ctx->dsi_regs + off + 0x00),
					 readl(ctx->dsi_regs + off + 0x04),
					 readl(ctx->dsi_regs + off + 0x08),
					 readl(ctx->dsi_regs + off + 0x0c),
					 readl(ctx->dsi_regs + off + 0x10),
					 readl(ctx->dsi_regs + off + 0x14),
					 readl(ctx->dsi_regs + off + 0x18),
					 readl(ctx->dsi_regs + off + 0x1c));
			}
		}
		msleep(500);
		vivo_y21l_dump(ctx, "b");
	}

	if (ctx->dsi_regs) {
		u32 ctrl;

		if (tpg_enable && !ctx->tpg_on) {
			dev_info(dev, "WB51 tpg before: ctrl=%#x init=%#x main=%#x vid=%#x\n",
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_CTRL),
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_INIT_VAL),
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_MAIN_CTRL),
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_VIDEO_CFG));
			msm_dsi_host_test_pattern_en(ctx->dsi->host);
			ctx->tpg_on = true;
			dev_info(dev, "WB51 tpg after: ctrl=%#x init=%#x main=%#x vid=%#x\n",
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_CTRL),
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_INIT_VAL),
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_MAIN_CTRL),
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_VIDEO_CFG));
		} else if (!tpg_enable && ctx->tpg_on) {
			ctrl = readl(ctx->dsi_regs + Y21L_DSI_TPG_CTRL);
			writel(ctrl & ~1u, ctx->dsi_regs + Y21L_DSI_TPG_CTRL);
			ctx->tpg_on = false;
			dev_info(dev, "WB51 tpg off: ctrl %#x -> %#x\n", ctrl,
				 readl(ctx->dsi_regs + Y21L_DSI_TPG_CTRL));
		}
	}

	if (++ctx->dbg_tick < 300)
		schedule_delayed_work(&ctx->dbg_work, msecs_to_jiffies(2000));
}

static int vivo_y21l_probe(struct mipi_dsi_device *dsi)
{
	struct device *dev = &dsi->dev;
	struct vivo_y21l *ctx;
	int ret;

	ctx = devm_kzalloc(dev, sizeof(*ctx), GFP_KERNEL);
	if (!ctx)
		return -ENOMEM;

	ctx->mdp = devm_ioremap(dev, Y21L_MDP_PHYS, Y21L_MDP_SIZE);
	ctx->dsi_regs = devm_ioremap(dev, Y21L_DSI_PHYS, Y21L_DSI_SIZE);
	INIT_DELAYED_WORK(&ctx->dbg_work, vivo_y21l_dbg_work);
	dev_info(dev, "WB49 ioremap mdp=%p dsi=%p\n", ctx->mdp, ctx->dsi_regs);
	dev_info(dev, "WB52 panel driver v52: flushfix=%d action knob /sys/module/%s/parameters/{flushfix,action,tpg}\n",
		 flushfix, KBUILD_MODNAME);

	ctx->vdd = devm_regulator_get(dev, "vdd");
	if (IS_ERR(ctx->vdd))
		return dev_err_probe(dev, PTR_ERR(ctx->vdd), "Failed to get vdd supply\n");

	ctx->vddio = devm_regulator_get(dev, "vddio");
	if (IS_ERR(ctx->vddio))
		return dev_err_probe(dev, PTR_ERR(ctx->vddio), "Failed to get vddio supply\n");

	ctx->reset_gpio = devm_gpiod_get(dev, "reset", GPIOD_OUT_HIGH);
	if (IS_ERR(ctx->reset_gpio))
		return dev_err_probe(dev, PTR_ERR(ctx->reset_gpio), "Failed to get reset gpio\n");

	ctx->dsi = dsi;
	mipi_dsi_set_drvdata(dsi, ctx);

	drm_panel_init(&ctx->panel, dev, &vivo_y21l_panel_funcs,
		       DRM_MODE_CONNECTOR_DSI);
	ctx->panel.prepare_prev_first = true;

	ret = drm_panel_of_backlight(&ctx->panel);
	if (ret)
		return ret;

	dev_info(dev, "WB40 panel.backlight=%p%s\n", ctx->panel.backlight,
		 ctx->panel.backlight ? "" : " (NONE!)");

	drm_panel_add(&ctx->panel);

	/* v46: 视频模式，且按 LK 实测配置选 burst + HSA_HE
	 * （LK videopanel_info: traffic_mode=2(burst)、hsync_pulse=1 -> PULSE_MODE_HSA_HE）。 */
	dsi->mode_flags = MIPI_DSI_MODE_VIDEO | MIPI_DSI_MODE_VIDEO_BURST |
			  MIPI_DSI_MODE_VIDEO_HSE;
	dsi->format = MIPI_DSI_FMT_RGB888;
	dsi->lanes = 2;

	/* v43: 把面板自己声明的时序打进 kmsg，避免"以为的时序"和"实际的时序"不一致 */
	dev_info(dev, "WB40 panel mode: %ux%u clk=%u htotal=%u vtotal=%u "
		 "hsync=%u-%u vsync=%u-%u flags=0x%x lanes=%u flags_dsi=0x%lx\n",
		 vivo_y21l_mode.hdisplay, vivo_y21l_mode.vdisplay, vivo_y21l_mode.clock,
		 vivo_y21l_mode.htotal, vivo_y21l_mode.vtotal,
		 vivo_y21l_mode.hsync_start, vivo_y21l_mode.hsync_end,
		 vivo_y21l_mode.vsync_start, vivo_y21l_mode.vsync_end,
		 vivo_y21l_mode.flags, dsi->lanes, dsi->mode_flags);

	ret = mipi_dsi_attach(dsi);
	if (ret < 0) {
		drm_panel_remove(&ctx->panel);
		return dev_err_probe(dev, ret, "Failed to attach to DSI host\n");
	}

	return 0;
}

static void vivo_y21l_remove(struct mipi_dsi_device *dsi)
{
	struct vivo_y21l *ctx = mipi_dsi_get_drvdata(dsi);

	cancel_delayed_work_sync(&ctx->dbg_work);
	mipi_dsi_detach(dsi);
	drm_panel_remove(&ctx->panel);
}

static const struct of_device_id vivo_y21l_of_match[] = {
	{ .compatible = "vivo,y21l-nt35510s" },
	{ }
};
MODULE_DEVICE_TABLE(of, vivo_y21l_of_match);

static struct mipi_dsi_driver vivo_y21l_driver = {
	.probe = vivo_y21l_probe,
	.remove = vivo_y21l_remove,
	.driver = {
		.name = "panel-vivo-y21l-nt35510s",
		.of_match_table = vivo_y21l_of_match,
	},
};
module_mipi_dsi_driver(vivo_y21l_driver);

MODULE_AUTHOR("Y21L mainline port");
MODULE_DESCRIPTION("Novatek NT35510s FW VGA DSI panel for vivo Y21L");
MODULE_LICENSE("GPL");

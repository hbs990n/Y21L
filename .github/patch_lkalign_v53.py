#!/usr/bin/env python3
"""v53: 把 LK WBDT 实测的显示链路寄存器值固化进面板驱动。

背景（2026-12-03/04）：
  LK 渲染链路采集（WBDT，来自 lk1st-trace-pd1419）实测到 LK 上屏时写的准确值：
    WBDT[pipe]  base=0x1a05000 fb_base=0x83201000 stride=0x5a0 fmt=0x2243f
    WBDT[mixer] CTL_TOP=0x1f20 DISP_INTF_SEL=0x100
    WBDT[dsi ]  VID_CFG0=0x90009230 HS_TIMER=0x3fd08 CTRL=0x133
                ACT_H=0x2720092 ACT_V=0x3760020 TOTAL=0x37b02bd
                HSYNC=0x460000 VPOS=0x50000 DB=0x1 ERR_MASK0=0x3f03be0
    WBDT[on ]   CTL0_FLUSH(0x1a02018)=0x40022041
                TE(0x1a6b800)=1 intf_offset=0x59100 dest=1

  关键差异：主线 MDP CTL_FLUSH 从没置 BIT(30)。LK 源码 mdss_mdp_set_flush()
  对 HW_REV_106(=msm8916 v1.6) 明确 |BIT(30)（"MDP INTF registers are
  double buffered"），主线 cfg 的 flush_hw_mask=0x4003ffff 本就允许该位，
  但 crtc.flush 实测 0x20840 —— flush 没锁存，MDP 提交了画面却不生效。

  本补丁在面板驱动 enable() 的 flushfix 路径里，用内核态 ioremap（合法）
  按 LK 值写一遍 MDP/DSI/PHY 寄存器。只加寄存器写入，不改初始化时序。

用法: python3 patch_lkalign_v53.py <内核树根>
"""
import os
import sys


def patch(path, old, new, tag):
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        s = f.read()
    n = s.count(old)
    if n != 1:
        print("FAIL %s: anchor count=%d (expect 1)" % (tag, n))
        sys.exit(1)
    s = s.replace(old, new, 1)
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(s)
    print("OK   %s" % tag)


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: patch_lkalign_v53.py <kernel-tree>")
    root = sys.argv[1]
    p = os.path.join(root, "drivers/gpu/drm/panel/panel-vivo-y21l-nt35510s.c")
    if not os.path.isfile(p):
        sys.exit("panel driver not found: " + p)

    # 1) 加 LK 值常量（插在 TIMING_DB_MODE 宏之后）
    # 锚点带后一行注释，注入内容不含该注释 -> 重跑时 anchor count=0 报错退出（幂等安全）
    anchor1 = ("#define Y21L_DSI_TIMING_DB_MODE_PHYS 0x1e8\n"
               "\n"
               "/* v50: 1 = DSI 控制器输出棋盘格测试图案")
    inject1 = r'''#define Y21L_DSI_TIMING_DB_MODE_PHYS 0x1e8

/* v53: LK WBDT 实测的"标准答案"寄存器值（WBDT 串口采集，非源码推算） */
#define Y21L_LK_VID_CFG0          0x90009230u  /* bit31(last-line interleave) + burst + RGB888 */
#define Y21L_LK_HS_TIMER          0x0003fd08u
#define Y21L_LK_ERR_MASK0         0x03f03be0u
#define Y21L_LK_DSI_CTRL          0x00000133u  /* ENABLE|VID_MODE|LANE0/1|CLK */
#define Y21L_LK_ACT_H             0x02720092u
#define Y21L_LK_ACT_V             0x03760020u
#define Y21L_LK_TOTAL             0x037b02bdu
#define Y21L_LK_HSYNC             0x00460000u
#define Y21L_LK_VPOS              0x00050000u
#define Y21L_LK_CTL0_FLUSH        0x40022041u  /* DMA/RGB pipe + BIT(30) double-buffer latch */
#define Y21L_MDP_CTL0_FLUSH_OFF   0x00001018u  /* 0x1a01000 + 0x1018 = 0x1a02018 */
#define Y21L_MDP_TE_PHYS          0x0006b800u  /* 0x1a01000 + 0x6b800 = 0x1a6b800 (LK intf1+offset) */
#define Y21L_DSI_PHY_PHYS         0x01a98500u  /* DSI PHY 独立基址 */
#define Y21L_DSI_PHY_SIZE         0x1000u
#define Y21L_DSI_PHY_TIMING_OFF   0x140u       /* PHY timing 12 寄存器起始偏移 */
/* LK mdss_dsi_phy_db: 12 x dphy timing */
static const u32 y21l_lk_phy_timing[12] = {
	0x83, 0x1c, 0x12, 0x00, 0x40, 0x42,
	0x18, 0x28, 0x23, 0x03, 0x04, 0x00,
};

/* v50: 1 = DSI 控制器输出棋盘格测试图案'''
    patch(p, anchor1, inject1, "v53 constants")

    # 1b) struct 加 phy_regs 字段
    patch(p, "\tvoid __iomem *dsi_regs;\n\tstruct delayed_work dbg_work;",
              "\tvoid __iomem *dsi_regs;\n\tvoid __iomem *phy_regs;\n\tstruct delayed_work dbg_work;",
              "v53 struct phy_regs")

    # 2) 在 vivo_y21l_dsi_flush_restart 之前插入 apply 函数
    anchor2 = "static void vivo_y21l_dsi_flush_restart(struct vivo_y21l *ctx)\n{"
    func = r'''/* v53: 按 LK WBDT 实测值重写全链路寄存器（内核态 ioremap，合法）。
 * 在 flushfix 路径里调用：先写配置，再走原有的 DB flush + engine restart。 */
static void vivo_y21l_lk_apply(struct vivo_y21l *ctx)
{
	void __iomem *d = ctx->dsi_regs;
	void __iomem *m = ctx->mdp;
	void __iomem *phy = ctx->phy_regs;
	int i;

	if (!d || !m)
		return;

	/* --- DSI host 配置对齐 LK --- */
	writel(Y21L_LK_VID_CFG0, d + Y21L_DSI_VID_CFG0_PHYS);
	writel(Y21L_LK_HS_TIMER, d + Y21L_DSI_HS_TIMER_PHYS);
	writel(Y21L_LK_ERR_MASK0, d + Y21L_DSI_ERR_INT_MASK0_PHYS);
	/* 时序寄存器（主线已算对，仍按 LK 值再写一遍确保一致） */
	writel(Y21L_LK_ACT_H, d + Y21L_DSI_ACTIVE_H_PHYS);
	writel(Y21L_LK_ACT_V, d + Y21L_DSI_ACTIVE_V_PHYS);
	writel(Y21L_LK_TOTAL, d + Y21L_DSI_TOTAL_PHYS);
	writel(Y21L_LK_HSYNC, d + Y21L_DSI_HSYNC_PHYS);
	writel(Y21L_LK_VPOS, d + Y21L_DSI_VSYNC_VPOS_PHYS);

	/* --- DSI PHY timing 12 值对齐 LK（PHY 独立基址）--- */
	if (phy) {
		for (i = 0; i < 12; i++)
			writel(y21l_lk_phy_timing[i],
			       phy + Y21L_DSI_PHY_TIMING_OFF + 4 * i);
	}

	/* --- MDP5: LK 的 CTL0_FLUSH（含 BIT30 双缓冲锁存）--- */
	writel(Y21L_LK_CTL0_FLUSH, m + Y21L_MDP_CTL0_FLUSH_OFF);

	dev_info(&ctx->dsi->dev,
		 "WB53 lk_apply: VID=%#x HS=%#x ERR=%#x CTRL=%#x MDP_FLUSH=%#x PHY12=applied\n",
		 readl(d + Y21L_DSI_VID_CFG0_PHYS), readl(d + Y21L_DSI_HS_TIMER_PHYS),
		 readl(d + Y21L_DSI_ERR_INT_MASK0_PHYS), readl(d + Y21L_DSI_CTRL_PHYS),
		 readl(m + Y21L_MDP_CTL0_FLUSH_OFF));
}

''' + anchor2
    patch(p, anchor2, func, "v53 lk_apply function")

    # 3) 在 flush_restart 里调用 lk_apply（在 log 之后、读时序之前）
    anchor3 = '''\tvivo_y21l_dsi_log(ctx, "pre-fix");

\tah = readl(d + Y21L_DSI_ACTIVE_H_PHYS);'''
    new3 = '''\tvivo_y21l_dsi_log(ctx, "pre-fix");

\t/* v53: 先按 LK 实测值重写全链路寄存器，再做 DB flush + restart */
\tvivo_y21l_lk_apply(ctx);

\tah = readl(d + Y21L_DSI_ACTIVE_H_PHYS);'''
    patch(p, anchor3, new3, "v53 call in flush_restart")

    # 4) LK 最后一步：TE 重启（在 engine restart 之后）
    anchor4 = '''\twritel(ctrl, d + Y21L_DSI_CTRL_PHYS);\t\t\t/* video on */

\tdev_info(dev, "WB52 flush+restart done: ctrl %#x ah=%#x av=%#x tot=%#x "'''
    new4 = '''\twritel(ctrl, d + Y21L_DSI_CTRL_PHYS);\t\t\t/* video on */

\t/* v53: LK mdp_dsi_video_on 最后一步 —— TIMING_ENGINE_EN 0->1 重启扫描 */
\tif (ctx->mdp) {
\t\twritel(0, ctx->mdp + Y21L_MDP_TE_PHYS);
\t\tudelay(300);
\t\twritel(1, ctx->mdp + Y21L_MDP_TE_PHYS);
\t}

\tdev_info(dev, "WB53 flush+restart+TE done: ctrl %#x ah=%#x av=%#x tot=%#x "'''
    patch(p, anchor4, new4, "v53 TE restart")

    # 5) probe 里 ioremap PHY 基址
    patch(p, "\tctx->dsi_regs = devm_ioremap(dev, Y21L_DSI_PHYS, Y21L_DSI_SIZE);\n",
              "\tctx->dsi_regs = devm_ioremap(dev, Y21L_DSI_PHYS, Y21L_DSI_SIZE);\n"
              "\tctx->phy_regs = devm_ioremap(dev, Y21L_DSI_PHY_PHYS, Y21L_DSI_PHY_SIZE);\n",
              "v53 phy ioremap")

    print("v53 lkalign patch applied OK")


if __name__ == "__main__":
    main()

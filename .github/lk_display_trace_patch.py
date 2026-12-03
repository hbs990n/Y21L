#!/usr/bin/env python3
"""给干净 lk2nd 23.1 打补丁：在 MIPI_VIDEO_PANEL 整条渲染链路各层加串口日志（WBDT）。

用法: python3 lk_display_trace_patch.py <lk2nd源码根目录>

目的：LK fastboot 在同一块 NT35510s 面板上能正常出图（纯黑背景+彩色字），
主线内核却是静止雪花，连 DSI TPG 自产棋盘格都不显示。为拿到"标准答案"，
在 LK 开机渲染链路每一层用 dprintf(ALWAYS) 打印实际写入的寄存器值到串口，
启动时串口直连即可采集，逐层与主线对比，定位到底哪一步配置不同。

日志层（统一前缀 WBDT，便于 collect 归类）：
  [cfg ]  display.c   : 走 MIPI_VIDEO_PANEL / cmd 分支
  [pipe]  mdp5.c      : DMA pipe SRC_ADDR / STRIDE / SIZE / FORMAT（fb 物理地址绑定）
  [mixer] mdp5.c      : layer mixer / CTL_TOP / DISP_INTF_SEL
  [on  ]  mdp5.c      : CTL_FLUSH mask / TIMING_ENGINE_EN 地址与值（真正启动扫描）
  [dsi ]  mipi_dsi.c  : VIDEO_MODE_CTRL / HS_TIMER / TIMING_DB_MODE / CTRL

所有值都是寄存器最终写入值，直接可与主线 kmsg 里的 WB52 dump 对比。
只加日志，不改任何硬件配置行为；dprintf(ALWAYS) 保证串口可见。
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'lk2nd'
fails = []
MARK = 'WBDT'

def patch(relpath, fn, tag):
    p = os.path.join(root, relpath)
    if not os.path.exists(p):
        fails.append('%s: 文件不存在 %s' % (tag, relpath))
        return
    s = open(p, encoding='utf-8', errors='surrogateescape').read()
    if MARK in s:
        print('%s: 已打过（幂等跳过） %s' % (tag, relpath))
        return
    new = fn(s)
    if new == s:
        fails.append('%s: 未匹配到锚点 %s' % (tag, relpath))
        return
    open(p, 'w', encoding='utf-8', errors='surrogateescape').write(new)
    print('%s: 已应用 %s' % (tag, relpath))

def rep(s, old, new, tag):
    if old not in s:
        fails.append('锚点缺失[%s]: %r' % (tag, old[:100]))
        return s
    return s.replace(old, new, 1)

# ---------------------------------------------------------------- display.c
def patch_display(s):
    s = rep(s,
        r'''		dprintf(INFO, "Config MIPI_VIDEO_PANEL.\n");
''',
        r'''		dprintf(INFO, "Config MIPI_VIDEO_PANEL.\n");
		dprintf(ALWAYS, "WBDT[cfg] panel=VIDEO xres=%u yres=%u\n",
			pinfo->xres, pinfo->yres);
''', 'display-cfg-video')
    s = rep(s,
        r'''		dprintf(INFO, "Config MIPI_CMD_PANEL.\n");
''',
        r'''		dprintf(INFO, "Config MIPI_CMD_PANEL.\n");
		dprintf(ALWAYS, "WBDT[cfg] panel=CMD xres=%u yres=%u\n",
			pinfo->xres, pinfo->yres);
''', 'display-cfg-cmd')
    s = rep(s,
        r'''		dprintf(INFO, "Turn on MIPI_VIDEO_PANEL.\n");
''',
        r'''		dprintf(INFO, "Turn on MIPI_VIDEO_PANEL.\n");
		dprintf(ALWAYS, "WBDT[on ] MIPI_VIDEO_PANEL on\n");
''', 'display-on-video')
    return s

# ---------------------------------------------------------------- mdp5.c
def patch_mdp5(s):
    # 1) pipe: 替换已有 SPEW 日志为 ALWAYS + 补全实际寄存器写值
    s = rep(s,
        r'''	dprintf(SPEW,"%s: src=%x fb_off=%x src_xy=%x dst_xy=%x\n",
			 __func__, out_size, fb_off, src_xy, dst_xy);
''',
        r'''	dprintf(ALWAYS, "WBDT[pipe] base=%#x fb_base=%#x stride=%#x img=%#x out=%#x fmt=%#x op=%#x\n",
			 pipe_base, (uint32_t)fb->base, stride, img_size, out_size, 0x0002243F, flip_bits);
''', 'mdp5-pipe')

    # 2) video_config 末尾: 打印 CTL_TOP / DISP_INTF_SEL
    s = rep(s,
        r'''	writel(0x1111, MDP_VIDEO_INTF_UNDERFLOW_CTL);
	writel(0x01, MDP_UPPER_NEW_ROI_PRIOR_RO_START);
	writel(0x01, MDP_LOWER_NEW_ROI_PRIOR_TO_START);

	return 0;
}

int mdp_edp_config''',
        r'''	writel(0x1111, MDP_VIDEO_INTF_UNDERFLOW_CTL);
	writel(0x01, MDP_UPPER_NEW_ROI_PRIOR_RO_START);
	writel(0x01, MDP_LOWER_NEW_ROI_PRIOR_TO_START);

	dprintf(ALWAYS, "WBDT[mixer] CTL_TOP=%#x DISP_INTF_SEL=%#x intf_sel=%#x sintf_sel=%#x\n",
		readl(MDP_CTL_0_BASE + CTL_TOP), readl(MDP_DISP_INTF_SEL), intf_sel, sintf_sel);
	return 0;
}

int mdp_edp_config''', 'mdp5-mixer')

    # 3) video_on: 打印 flush mask 与 TE 地址/值
    s = rep(s,
        r'''	writel(0x01, timing_engine_en + mdss_mdp_intf_offset());

	return NO_ERROR;
}
''',
        r'''	writel(0x01, timing_engine_en + mdss_mdp_intf_offset());

	dprintf(ALWAYS, "WBDT[on ] CTL0_FLUSH_addr=%#x ctl0_flush_val=%#x TE_addr=%#x TE_val=%#x intf_offset=%#x dest=%d\n",
		(unsigned)(MDP_CTL_0_BASE + CTL_FLUSH), ctl0_reg_val,
		timing_engine_en + mdss_mdp_intf_offset(),
		readl(timing_engine_en + mdss_mdp_intf_offset()),
		mdss_mdp_intf_offset(), pinfo->dest);
	return NO_ERROR;
}
''', 'mdp5-on')
    return s

# ---------------------------------------------------------------- mipi_dsi.c
def patch_dsi(s):
    s = rep(s,
        r'''	writel(interleav << 30 | 0 << 24 | 0 << 20 | lane_en << 4
			| 0x103, ctl_base + CTRL);
	if (dsc) {
''',
        r'''	writel(interleav << 30 | 0 << 24 | 0 << 20 | lane_en << 4
			| 0x103, ctl_base + CTRL);
	dprintf(ALWAYS, "WBDT[dsi ] ctl_base=%#x VID_CFG0=%#x HS_TIMER=%#x CTRL=%#x ACT_H=%#x ACT_V=%#x TOTAL=%#x HSYNC=%#x VPOS=%#x DB=%#x ERR_MASK0=%#x\n",
		ctl_base, readl(ctl_base + VIDEO_MODE_CTRL), readl(ctl_base + HS_TIMER_CTRL),
		readl(ctl_base + CTRL), readl(ctl_base + VIDEO_MODE_ACTIVE_H),
		readl(ctl_base + VIDEO_MODE_ACTIVE_V), readl(ctl_base + VIDEO_MODE_TOTAL),
		readl(ctl_base + VIDEO_MODE_HSYNC), readl(ctl_base + VIDEO_MODE_VSYNC_VPOS),
		readl(ctl_base + TIMING_DB_MODE), readl(ctl_base + ERR_INT_MASK0));
	if (dsc) {
''', 'dsi-vidcfg')
    return s

patch('platform/msm_shared/display.c', patch_display, 'display')
patch('platform/msm_shared/mdp5.c', patch_mdp5, 'mdp5')
patch('platform/msm_shared/mipi_dsi.c', patch_dsi, 'mipi_dsi')

if fails:
    print('\n补丁失败：')
    for f in fails:
        print('  ' + f)
    sys.exit(1)
print('\nWBDT display trace 补丁全部应用成功')

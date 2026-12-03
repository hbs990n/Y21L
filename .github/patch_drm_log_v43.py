#!/usr/bin/env python3
"""patch_drm_log_v43.py —— 给 msm DRM 显示链路"每一层"注入 pr_info 日志。

用法:
    python3 .github/patch_drm_log_v43.py <内核树根>

背景（v43）：
  v42 打开 drm.debug=0x7 之后，msm 驱动里的 DBG()（=DRM_DEBUG_DRIVER）点位太稀疏，
  只能证明"atomic commit 走通了"，看不到 DSI 时序/PHY 锁没锁/plane 到底推了什么。
  本脚本在显示链路的每一层插入带 **实际数值** 的 pr_info，统一前缀 "WBLOG"，
  这样一条 dmesg 就能回答：
    - MDP5 是否真的把 plane 推到某个 LM/CTL 上（src/dst/fmt/pipe）
    - CTL flush mask / timing engine 是否真的置了 1
    - DSI 的 htotal/vtotal/lane/bpp/traffic mode 是多少（video burst 还是 sync-pulse）
    - DSI PHY 的 PLL 有没有锁上、dphy timing 参数是多少
    - 面板 DCS 初始化是否全部成功

安全策略：
  - 每处插入都要求 anchor **在文件里唯一**，不唯一或找不到 -> 直接报错退出（build 失败），
    避免"日志没插进去但编译成功"这种静默失败。
  - 不做行号定位，只看锚点文本，内核小版本漂移也能用。
"""
import os
import sys

# (相对路径, 唯一锚点, 插入代码, 说明)
INSERTS = [
    # ---------------- MDP5 CRTC ----------------
    (
        "drivers/gpu/drm/msm/disp/mdp5/mdp5_crtc.c",
        "\tmode = &crtc->state->adjusted_mode;",
        '\tpr_info("WBLOG crtc.mode_set_nofb %s: " DRM_MODE_FMT " lm=%u r_mixer=%d\\n",\n'
        '\t\tcrtc->name, DRM_MODE_ARG(mode), lm, r_mixer ? 1 : 0);\n',
        "crtc.mode_set_nofb",
    ),
    (
        "drivers/gpu/drm/msm/disp/mdp5/mdp5_crtc.c",
        "\t/* Restore vblank irq handling after power is enabled */",
        '\tpr_info("WBLOG crtc.enable %s: mode=%dx%d clk=%d htotal=%d vtotal=%d cmd_mode=%d lm=%u\\n",\n'
        '\t\tcrtc->name, crtc->state->adjusted_mode.hdisplay,\n'
        '\t\tcrtc->state->adjusted_mode.vdisplay,\n'
        '\t\tcrtc->state->adjusted_mode.clock,\n'
        '\t\tcrtc->state->adjusted_mode.htotal,\n'
        '\t\tcrtc->state->adjusted_mode.vtotal,\n'
        '\t\tmdp5_cstate->cmd_mode,\n'
        '\t\tmdp5_cstate->pipeline.mixer ? mdp5_cstate->pipeline.mixer->lm : 0xffff);\n',
        "crtc.enable",
    ),
    (
        "drivers/gpu/drm/msm/disp/mdp5/mdp5_crtc.c",
        "\tmdp5_crtc->flushed_mask = crtc_flush_all(crtc);",
        '\tpr_info("WBLOG crtc.flush %s: flushed_mask=0x%x plane_mask=0x%x cmd_mode=%d ctl=%d\\n",\n'
        '\t\tcrtc->name, mdp5_crtc->flushed_mask, crtc->state->plane_mask,\n'
        '\t\tmdp5_cstate->cmd_mode, mdp5_cstate->ctl ? 1 : 0);\n',
        "crtc.flush",
    ),
    # ---------------- MDP5 PLANE ----------------
    (
        "drivers/gpu/drm/msm/disp/mdp5/mdp5_plane.c",
        '\tDBG("%s: update", plane->name);',
        '\tif (new_state)\n'
        '\t\tpr_info("WBLOG plane.update %s: en=%d fb_id=%d src=%u,%u %ux%u dst=%d,%d %ux%u\\n",\n'
        '\t\t\tplane->name, plane_enabled(new_state),\n'
        '\t\t\tnew_state->fb ? new_state->fb->base.id : -1,\n'
        '\t\t\tnew_state->src.x1 >> 16, new_state->src.y1 >> 16,\n'
        '\t\t\t(unsigned int)drm_rect_width(&new_state->src) >> 16,\n'
        '\t\t\t(unsigned int)drm_rect_height(&new_state->src) >> 16,\n'
        '\t\t\tnew_state->dst.x1, new_state->dst.y1,\n'
        '\t\t\t(unsigned int)drm_rect_width(&new_state->dst),\n'
        '\t\t\t(unsigned int)drm_rect_height(&new_state->dst));\n',
        "plane.update",
    ),
    (
        "drivers/gpu/drm/msm/disp/mdp5/mdp5_plane.c",
        "\tcrtc_h = drm_rect_height(dest);",
        '\tpr_info("WBLOG plane.mode_set %s: pipe=%d fmt=0x%x src=%u,%u %ux%u dst=%d,%d %ux%u\\n",\n'
        '\t\tplane->name, (int)pipe, pix_format, src_x, src_y, src_w, src_h,\n'
        '\t\tcrtc_x, crtc_y, crtc_w, crtc_h);\n',
        "plane.mode_set",
    ),
    # ---------------- MDP5 ENCODER ----------------
    (
        "drivers/gpu/drm/msm/disp/mdp5/mdp5_encoder.c",
        "\tctrl_pol = 0;",
        '\tpr_info("WBLOG enc.vid_mode_set intf=%d: " DRM_MODE_FMT " flags=0x%x\\n",\n'
        '\t\tintf, DRM_MODE_ARG(mode), mode->flags);\n',
        "enc.vid_mode_set",
    ),
    (
        "drivers/gpu/drm/msm/disp/mdp5/mdp5_encoder.c",
        "\tmdp5_write(mdp5_kms, REG_MDP5_INTF_TIMING_ENGINE_EN(intfn), 1);",
        '\tpr_info("WBLOG enc.timing_engine_en intf=%d <= 1\\n", intfn);\n',
        "enc.timing_engine_en",
    ),
    (
        "drivers/gpu/drm/msm/disp/mdp5/mdp5_encoder.c",
        "\t\t\tintf->mode = MDP5_INTF_MODE_NONE;\n\t}",
        '\tpr_info("WBLOG enc.set_intf_mode cmd_mode=%d -> intf->mode=%d type=%d\\n",\n'
        '\t\tcmd_mode, intf->mode, intf->type);\n',
        "enc.set_intf_mode",
    ),
    # ---------------- DSI HOST ----------------
    (
        "drivers/gpu/drm/msm/dsi/dsi_host.c",
        "\tbool wide_bus_enabled = msm_dsi_host_is_wide_bus_enabled(&msm_host->base);",
        '\tpr_info("WBLOG dsi.timing: %dx%d clk=%d htotal=%u vtotal=%u hs_end=%u vs_end=%u "\n'
        '\t\t"ha_start=%u va_start=%u lanes=%u fmt=%d mode_flags=0x%lx\\n",\n'
        '\t\tmode->hdisplay, mode->vdisplay, mode->clock,\n'
        '\t\th_total, v_total, hs_end, vs_end, ha_start, va_start,\n'
        '\t\tmsm_host->lanes, (int)msm_host->format, msm_host->mode_flags);\n',
        "dsi.timing",
    ),
    (
        "drivers/gpu/drm/msm/dsi/dsi_host.c",
        "\tu32 data = 0, lane_ctrl = 0;",
        '\tpr_info("WBLOG dsi.ctrl_enable: mode_flags=0x%lx video=%d burst=%d sync_pulse=%d fmt=%d\\n",\n'
        '\t\tflags, !!(flags & MIPI_DSI_MODE_VIDEO), !!(flags & MIPI_DSI_MODE_VIDEO_BURST),\n'
        '\t\t!!(flags & MIPI_DSI_MODE_VIDEO_SYNC_PULSE), (int)mipi_fmt);\n',
        "dsi.ctrl_enable",
    ),
    (
        "drivers/gpu/drm/msm/dsi/dsi_host.c",
        "\t\tdsi_write(msm_host, REG_DSI_VID_CFG0, data);",
        '\t\tpr_info("WBLOG dsi.VID_CFG0=0x%08x traffic_mode=%d\\n",\n'
        '\t\t\tdata, (int)dsi_get_traffic_mode(flags));\n',
        "dsi.VID_CFG0",
    ),
    (
        "drivers/gpu/drm/msm/dsi/dsi_host.c",
        "\tdsi_timing_setup(msm_host, is_bonded_dsi);\n\tdsi_sw_reset(msm_host);",
        '\tpr_info("WBLOG dsi.power_on: byte_clk=%lu pix_clk=%lu src_clk=%lu power_on=%d\\n",\n'
        '\t\tmsm_host->byte_clk_rate, msm_host->pixel_clk_rate,\n'
        '\t\tmsm_host->src_clk_rate, msm_host->power_on);\n',
        "dsi.power_on",
    ),
    # ---------------- DSI PHY (28nm) ----------------
    (
        "drivers/gpu/drm/msm/dsi/phy/dsi_phy_28nm.c",
        '\tVERB("rate=%lu, parent\'s=%lu", rate, parent_rate);',
        '\tpr_info("WBLOG phy.pll_set_rate: rate=%lu parent=%lu\\n", rate, parent_rate);\n',
        "phy.pll_set_rate",
    ),
    (
        "drivers/gpu/drm/msm/dsi/phy/dsi_phy_28nm.c",
        'BEFORE:\treturn locked ? 0 : -EINVAL;\n}\n\nstatic int dsi_pll_28nm_vco_prepare_hpm(',
        '\tpr_info("WBLOG phy.pll_lock: id=%d locked=%d\\n", pll_28nm->phy->id, locked);\n',
        "phy.pll_lock",
    ),
    (
        "drivers/gpu/drm/msm/dsi/phy/dsi_phy_28nm.c",
        "\tvoid __iomem *base = phy->base;\n\n\twritel(DSI_28nm_PHY_TIMING_CTRL_0_CLK_ZERO(timing->clk_zero),",
        '\tpr_info("WBLOG phy.dphy_timing: clk_zero=%u clk_trail=%u hs_exit=%u hs_zero=%u "\n'
        '\t\t"hs_prepare=%u hs_trail=%u hs_rqst=%u\\n",\n'
        '\t\ttiming->clk_zero, timing->clk_trail, timing->hs_exit, timing->hs_zero,\n'
        '\t\ttiming->hs_prepare, timing->hs_trail, timing->hs_rqst);\n',
        "phy.dphy_timing",
    ),
    # ---------------- DSI MANAGER ----------------
    (
        "drivers/gpu/drm/msm/dsi/dsi_manager.c",
        "\tret = dsi_mgr_phy_enable(id, phy_shared_timings);",
        '\tpr_info("WBLOG dsi_mgr.bridge_power_on: id=%d bonded=%d phy_enable=%d\\n",\n'
        '\t\tid, is_bonded_dsi, ret);\n',
        "dsi_mgr.power_on",
    ),
]


def apply_one(root, rel, anchor, code, tag):
    path = os.path.join(root, rel)
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        src = f.read()
    before = False
    if anchor.startswith("BEFORE:"):
        before = True
        anchor = anchor[len("BEFORE:"):]
    if code.strip() in src:
        print("  [skip] %s: already patched" % tag)
        return 0
    n = src.count(anchor)
    if n != 1:
        raise SystemExit(
            "FATAL %s: anchor found %d times in %s (need exactly 1)\n--- anchor ---\n%s"
            % (tag, n, rel, anchor)
        )
    if before:
        out = src.replace(anchor, code.rstrip("\n") + "\n" + anchor, 1)
    else:
        out = src.replace(anchor, anchor + "\n" + code.rstrip("\n"), 1)
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(out)
    print("  [ok]   %s (%s%s)" % (tag, rel, ", before" if before else ""))
    return 1


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: patch_drm_log_v43.py <kernel-root>")
    root = sys.argv[1]
    total = 0
    for rel, anchor, code, tag in INSERTS:
        total += apply_one(root, rel, anchor, code, tag)
    print("patch_drm_log_v43: %d/%d inserts applied" % (total, len(INSERTS)))
    if total == 0:
        raise SystemExit("FATAL: nothing applied")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""v56: CMD 模式第二次尝试（基于 v54 全部补丁之上）。

背景（v45 遗留问题，见 HANDOFF_2026-12-03_ml64_v45_cmdmode_result.md）：
  v45 切 cmd mode 暴露两个独立故障：
  A) dsi_cmd_dma_tx 等 CMD_DMA_DONE 中断超时(-110)，面板 38 条 DCS 一条没发出去；
  B) mdp5 pingpong_tearcheck 寄存器没被写入（SYNC_CFG_VSYNC/HEIGHT/INIT/RD_PTR/
     THRESH 全 0），pp_done 硬件中断永不产生 -> flip 卡死在 TIMING_0 flush。
     疑点：clk_round_rate(vsync_clk, 19200000) <= 0 提前 return，且 mode_set
     不检查返回值 -> 静默失败。

v56 策略（先让故障定位可观测，再做兜底修复）：
  1) panel: b1 0xfc->0xec（切回原厂 CMD 序列）；mode_flags 去掉 VIDEO/BURST/HSE，
     保留 NO_EOT_PACKET + CLOCK_NON_CONTINUOUS（v54 对齐 LK 的成果）。
  2) dsi_host.c TRIG_CTRL: cmd mode 去掉 TE（v45 同款，对齐原厂 0x8000）。
  3) dsi_cmd_dma_tx 超时时 dump 现场：CTRL/TRIG/CMDMA/INTR/STATUS0/BASE/LEN
     （WB56 dsi.cmdtx.TO）——直接回答"命令 DMA 为什么不完成"。
  4) mdp5_cmd_encoder.c tearcheck：setup 每个早退点加 WB56 日志；
     round_rate 失败时兜底继续写寄存器（vsync_clk_speed=19200000）；
     enable 的 clk_set_rate 也打日志；mode_set 打 setup 返回值。
     即使时钟 API 异常，寄存器也能写进去（是否 tick 由日志判断）。

用法: python3 patch_cmdfix_v56.py <内核树根>
安全: 锚点必须唯一，否则 FATAL。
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
        sys.exit("usage: patch_cmdfix_v56.py <kernel-tree>")
    root = sys.argv[1]

    # ---------- 1. panel driver ----------
    p = os.path.join(root, "drivers/gpu/drm/panel/panel-vivo-y21l-nt35510s.c")
    if not os.path.isfile(p):
        sys.exit("panel driver not found: " + p)

    # 1a) b1 切回 CMD 模式位（原厂 0xec）
    old1 = ("\t/* v46: DSIM 位；LK 原注释 \"Enable video mode on DSI\"，0xec|0x10 = 0xfc */\n"
            "\tmipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb1, 0xfc, 0x00);\n")
    new1 = ("\t/* v56: 切回原厂 CMD 模式（0xec，去掉 video-mode 位）。原厂 DTB 同为 ec 00 */\n"
            "\tmipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xb1, 0xec, 0x00);\n")
    patch(p, old1, new1, "v56 panel b1 fc->ec (cmd mode)")

    # 1b) mode_flags 去掉 VIDEO/BURST/HSE
    old2 = ("\t/* v54: 对齐 LK panel: tx_eot_append=0, force_clk_lane_hs=0。\n"
            "\t * dsi_host.c:878/897 依这两个 flag 决定 EOT 与连续时钟。 */\n"
            "\tdsi->mode_flags = MIPI_DSI_MODE_VIDEO | MIPI_DSI_MODE_VIDEO_BURST |\n"
            "\t\t\t  MIPI_DSI_MODE_VIDEO_HSE |\n"
            "\t\t\t  MIPI_DSI_MODE_NO_EOT_PACKET |\n"
            "\t\t\t  MIPI_DSI_CLOCK_NON_CONTINUOUS;\n")
    new2 = ("\t/* v56: 切回原厂 CMD 模式：去掉 VIDEO/BURST/HSE，保留 v54 的\n"
            "\t * NO_EOT_PACKET(tx_eot_append=0) 与 CLOCK_NON_CONTINUOUS(force_clk_lane_hs=0)。\n"
            "\t * dsi_host.c 依 VIDEO flag 区分 video/cmd 路径。 */\n"
            "\tdsi->mode_flags = MIPI_DSI_MODE_NO_EOT_PACKET |\n"
            "\t\t\t  MIPI_DSI_CLOCK_NON_CONTINUOUS;\n")
    patch(p, old2, new2, "v56 mode_flags -> cmd mode")

    # 1c) WB56 日志（挂在 WB54 mode_flags 日志后）
    marker3 = ("\tdev_info(dev, \"WB54 mode_flags: NO_EOT=%u NON_CONTINUOUS=%u\\n\",\n"
               "\t\t !!(dsi->mode_flags & MIPI_DSI_MODE_NO_EOT_PACKET),\n"
               "\t\t !!(dsi->mode_flags & MIPI_DSI_CLOCK_NON_CONTINUOUS));\n")
    new3 = marker3 + (
        "\tdev_info(dev, \"WB56 mode: CMD mode, flags=0x%lx b1=0xec00\\n\",\n"
        "\t\t dsi->mode_flags);\n")
    patch(p, marker3, new3, "v56 WB56 panel log")

    # ---------- 2. dsi_host.c ----------
    p = os.path.join(root, "drivers/gpu/drm/msm/dsi/dsi_host.c")

    # 2a) TRIG_CTRL: cmd mode 去掉 TE（v45 同款，对齐原厂 TRIG_CTRL=0x8000）
    old4 = ("\tdata = 0;\n"
            "\t/* Always assume dedicated TE pin */\n"
            "\tdata |= DSI_TRIG_CTRL_TE;\n"
            "\tdata |= DSI_TRIG_CTRL_MDP_TRIGGER(TRIGGER_NONE);\n"
            "\tdata |= DSI_TRIG_CTRL_DMA_TRIGGER(TRIGGER_SW);\n"
            "\tdata |= DSI_TRIG_CTRL_STREAM(msm_host->channel);\n"
            "\tif ((cfg_hnd->major == MSM_DSI_VER_MAJOR_6G) &&\n"
            "\t\t(cfg_hnd->minor >= MSM_DSI_6G_VER_MINOR_V1_2))\n"
            "\t\tdata |= DSI_TRIG_CTRL_BLOCK_DMA_WITHIN_FRAME;\n"
            "\tdsi_write(msm_host, REG_DSI_TRIG_CTRL, data);\n")
    new4 = ("\tdata = 0;\n"
            "\t/* WB56: 原厂 cmd mode TRIG_CTRL=0x8000（无 TE 位）。video mode 保持主线 */\n"
            "\tif (flags & MIPI_DSI_MODE_VIDEO)\n"
            "\t\tdata |= DSI_TRIG_CTRL_TE;\n"
            "\tdata |= DSI_TRIG_CTRL_MDP_TRIGGER(TRIGGER_NONE);\n"
            "\tdata |= DSI_TRIG_CTRL_DMA_TRIGGER(TRIGGER_SW);\n"
            "\tdata |= DSI_TRIG_CTRL_STREAM(msm_host->channel);\n"
            "\tif ((cfg_hnd->major == MSM_DSI_VER_MAJOR_6G) &&\n"
            "\t\t(cfg_hnd->minor >= MSM_DSI_6G_VER_MINOR_V1_2))\n"
            "\t\tdata |= DSI_TRIG_CTRL_BLOCK_DMA_WITHIN_FRAME;\n"
            "\tdsi_write(msm_host, REG_DSI_TRIG_CTRL, data);\n"
            "\tpr_info(\"WB56 dsi.trig_ctrl: video=%u trig=0x%08x\\n\",\n"
            "\t\t!!(flags & MIPI_DSI_MODE_VIDEO), data);\n")
    patch(p, old4, new4, "v56 trig_ctrl cmd no TE + log")

    # 2b) cmd DMA 超时现场 dump
    old5 = ("\tif (triggered) {\n"
            "\t\tret = wait_for_completion_timeout(&msm_host->dma_comp,\n"
            "\t\t\t\t\tmsecs_to_jiffies(200));\n"
            "\t\tDBG(\"ret=%d\", ret);\n"
            "\t\tif (ret == 0)\n"
            "\t\t\tret = -ETIMEDOUT;\n"
            "\t\telse\n"
            "\t\t\tret = len;\n")
    new5 = ("\tif (triggered) {\n"
            "\t\tret = wait_for_completion_timeout(&msm_host->dma_comp,\n"
            "\t\t\t\t\tmsecs_to_jiffies(200));\n"
            "\t\tDBG(\"ret=%d\", ret);\n"
            "\t\tif (ret == 0) {\n"
            "\t\t\tpr_info(\"WB56 dsi.cmdtx.TO: CTRL=%#x TRIG=%#x CMDMA=%#x INTR=%#x STAT0=%#x BASE=%#x LEN=%#x\\n\",\n"
            "\t\t\t\tdsi_read(msm_host, REG_DSI_CTRL),\n"
            "\t\t\t\tdsi_read(msm_host, REG_DSI_TRIG_CTRL),\n"
            "\t\t\t\tdsi_read(msm_host, REG_DSI_CMD_DMA_CTRL),\n"
            "\t\t\t\tdsi_read(msm_host, REG_DSI_INTR_CTRL),\n"
            "\t\t\t\tdsi_read(msm_host, REG_DSI_STATUS0),\n"
            "\t\t\t\tdsi_read(msm_host, REG_DSI_DMA_BASE),\n"
            "\t\t\t\tdsi_read(msm_host, REG_DSI_DMA_LEN));\n"
            "\t\t\tret = -ETIMEDOUT;\n"
            "\t\t} else\n"
            "\t\t\tret = len;\n")
    patch(p, old5, new5, "v56 cmd dma tx timeout dump")

    # ---------- 3. mdp5_cmd_encoder.c ----------
    p = os.path.join(root, "drivers/gpu/drm/msm/disp/mdp5/mdp5_cmd_encoder.c")

    # 3a) tearcheck_setup: 早退点日志 + round_rate 失败兜底
    old6 = ("\tvsync_clk_speed = clk_round_rate(mdp5_kms->vsync_clk, VSYNC_CLK_RATE);\n"
            "\tif (vsync_clk_speed <= 0) {\n"
            "\t\tDRM_DEV_ERROR(dev, \"vsync_clk round rate failed %ld\\n\",\n"
            "\t\t\t\t\t\t\tvsync_clk_speed);\n"
            "\t\treturn -EINVAL;\n"
            "\t}\n")
    new6 = ("\tvsync_clk_speed = clk_round_rate(mdp5_kms->vsync_clk, VSYNC_CLK_RATE);\n"
            "\tpr_info(\"WB56 pp.setup: pp_id=%d vtotal=%d vrefresh=%d round_rate=%ld\\n\",\n"
            "\t\tpp_id, mode->vtotal, drm_mode_vrefresh(mode), vsync_clk_speed);\n"
            "\tif (vsync_clk_speed <= 0) {\n"
            "\t\tDRM_DEV_ERROR(dev, \"vsync_clk round rate failed %ld\\n\",\n"
            "\t\t\t\t\t\t\tvsync_clk_speed);\n"
            "\t\t/* WB56: 兜底——不要因 round_rate 异常就放弃写寄存器 */\n"
            "\t\tvsync_clk_speed = VSYNC_CLK_RATE;\n"
            "\t}\n")
    patch(p, old6, new6, "v56 tearcheck setup round_rate fallback")

    # 3b) mode_set 打 setup 返回值
    old7 = ("\tpingpong_tearcheck_setup(encoder, mode);\n")
    new7 = ("\t{\n"
            "\t\tint r = pingpong_tearcheck_setup(encoder, mode);\n"
            "\t\tpr_info(\"WB56 pp.mode_set: setup=%d\\n\", r);\n"
            "\t}\n")
    patch(p, old7, new7, "v56 tearcheck mode_set log")

    # 3c) enable 打 clk_set_rate 结果
    old8 = ("\tret = clk_set_rate(mdp5_kms->vsync_clk,\n"
            "\t\tclk_round_rate(mdp5_kms->vsync_clk, VSYNC_CLK_RATE));\n"
            "\tif (ret) {\n")
    new8 = ("\tret = clk_set_rate(mdp5_kms->vsync_clk,\n"
            "\t\tclk_round_rate(mdp5_kms->vsync_clk, VSYNC_CLK_RATE));\n"
            "\tpr_info(\"WB56 pp.enable: clk_set_rate=%d\\n\", ret);\n"
            "\tif (ret) {\n")
    patch(p, old8, new8, "v56 tearcheck enable log")

    print("patch_cmdfix_v56: all applied OK")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""v54: 按 LK panel 配置关闭 EOT 包 + 关闭连续时钟（针对每帧 RDDSDR=0xF0）。

背景（2026-12-04）：
  v53 固化了 LK WBDT 实测寄存器（MDP flush BIT30 / VID_CFG0 bit31 / HS_TIMER /
  PHY timing 12 值），DSI 链路 PLL 锁、lane HS、MDP 提交零错误，但屏幕仍是
  静止雪花，面板 RDDSDR(0x0F)=0xF0（bit7 DSI 错 / bit6 D-PHY 错 / bit5 协议错 /
  bit4 包错）每帧复现，清 0 后 100ms 又变回来 —— 面板持续报链路错误、丢帧。

  LK 面板配置（lk_panel_nt35510s_fwvga_cmd.h + platform/msm_shared/mipi_dsi.c）：
    tx_eot_append = 0     -> EOT_PACKET_CTRL(0xCC) = 0（不追加 EOT 包）
    force_clk_lane_hs = 0 -> LANE_CTL(0xAC) bit28(CLKLN_HS_FORCE_REQUEST) = 0
  主线 dsi_host.c:
    :878  if (!(flags & MIPI_DSI_MODE_NO_EOT_PACKET)) data |= TX_EOT_APPEND;
    :897  if (!(flags & MIPI_DSI_CLOCK_NON_CONTINUOUS)) { ... CLKLN_HS_FORCE_REQUEST; }
  主线 mode_flags 两个都没设 -> 既追加 EOT 又强制连续时钟，与 LK 相反。
  本补丁在 panel probe 的 mode_flags 上补这两个 flag，并加 WB54 日志核对实际
  mode_flags 与 EOT/LANE_CTRL 寄存器值（确认生效，不是只改变量）。

用法: python3 patch_eot_clk_v54.py <内核树根>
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
        sys.exit("usage: patch_eot_clk_v54.py <kernel-tree>")
    root = sys.argv[1]
    p = os.path.join(root, "drivers/gpu/drm/panel/panel-vivo-y21l-nt35510s.c")
    if not os.path.isfile(p):
        sys.exit("panel driver not found: " + p)

    # 1) EOT / LANE_CTRL 物理偏移常量（插在 TIMING_DB_MODE 之后）
    anchor1 = ("#define Y21L_DSI_TIMING_FLUSH_PHYS 0x1e4\n"
               "#define Y21L_DSI_TIMING_DB_MODE_PHYS 0x1e8\n")
    inject1 = anchor1 + (
        "/* v54: LK panel = tx_eot_append 0 / force_clk_lane_hs 0 */\n"
        "#define Y21L_DSI_EOT_PACKET_CTRL_PHYS 0x0cc\n"
        "#define Y21L_DSI_LANE_CTRL_PHYS      0x0ac\n"
        "#define Y21L_DSI_LANE_CTRL_CLKLN_HS_FORCE 0x10000000u\n"
    )
    patch(p, anchor1, inject1, "v54 EOT/LANE_CTRL constants")

    # 2) mode_flags 补两个 flag（probe 里）
    old2 = ("\tdsi->mode_flags = MIPI_DSI_MODE_VIDEO | MIPI_DSI_MODE_VIDEO_BURST |\n"
            "\t\t\t  MIPI_DSI_MODE_VIDEO_HSE;\n")
    new2 = ("\t/* v54: 对齐 LK panel: tx_eot_append=0, force_clk_lane_hs=0。\n"
            "\t * dsi_host.c:878/897 依这两个 flag 决定 EOT 与连续时钟。 */\n"
            "\tdsi->mode_flags = MIPI_DSI_MODE_VIDEO | MIPI_DSI_MODE_VIDEO_BURST |\n"
            "\t\t\t  MIPI_DSI_MODE_VIDEO_HSE |\n"
            "\t\t\t  MIPI_DSI_MODE_NO_EOT_PACKET |\n"
            "\t\t\t  MIPI_DSI_CLOCK_NON_CONTINUOUS;\n")
    patch(p, old2, new2, "v54 mode_flags NO_EOT + NON_CONTINUOUS")

    # 3) probe 日志末尾加 WB54 mode_flags 核对
    marker3 = ("\t\t vivo_y21l_mode.flags, dsi->lanes, dsi->mode_flags);\n")
    new3 = marker3 + (
        "\tdev_info(dev, \"WB54 mode_flags: NO_EOT=%u NON_CONTINUOUS=%u\\n\",\n"
        "\t\t !!(dsi->mode_flags & MIPI_DSI_MODE_NO_EOT_PACKET),\n"
        "\t\t !!(dsi->mode_flags & MIPI_DSI_CLOCK_NON_CONTINUOUS));\n")
    patch(p, marker3, new3, "v54 WB54 mode_flags log")

    # 4) 在 flush_restart 的 post-fix 复核日志之后加 EOT/LANE_CTRL 实测值
    #    锚点是 v52 原始日志调用（v53 只改了WB53函数名这一行，此锚点不变）
    anchor4 = ('\tvivo_y21l_dsi_log(ctx, "post-fix");\n')
    new4 = anchor4 + (
        "\n\t/* v54: 复核 host 依 mode_flags 写出的 EOT / LANE_CTRL（只读，不覆盖） */\n"
        "\t{\n"
        "\t\tvoid __iomem *d = ctx->dsi_regs;\n"
        "\t\tu32 eot = d ? readl(d + Y21L_DSI_EOT_PACKET_CTRL_PHYS) : 0xffffffff;\n"
        "\t\tu32 lane = d ? readl(d + Y21L_DSI_LANE_CTRL_PHYS) : 0xffffffff;\n"
        "\t\tdev_info(dev, \"WB54 regs: EOT_CTRL=%#x LANE_CTRL=%#x clklk_hs_force=%u\\n\",\n"
        "\t\t\t eot, lane, !!(lane & Y21L_DSI_LANE_CTRL_CLKLN_HS_FORCE));\n"
        "\t}\n")
    patch(p, anchor4, new4, "v54 WB54 register log")

    print("v54 eot/clk patch applied OK")


if __name__ == "__main__":
    main()

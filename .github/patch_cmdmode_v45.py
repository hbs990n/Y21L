#!/usr/bin/env python3
"""patch_cmdmode_v45.py —— 让主线 msm DSI 的 cmd mode 在无 TE pin 的面板上能推帧。

背景（决定性证据，见 FINDINGS_2026-12-03_vendor_display.md）：
  原厂 Android 用命令模式面板（cmdline: qcom,mdss_dsi_nt35510s_fwvga_cmd），
  MDSS 寄存器 dump 里 REG_DSI_TRIG_CTRL(0x14) = 0x00008000 —— 只有
  BLOCK_DMA_WITHIN_FRAME，TE 位=0、MDP_TRIGGER=NONE、DMA_TRIGGER=NONE。
  即原厂是 MDP 主动推帧（auto refresh），**没有专用 TE pin**。

  主线 dsi_host.c 的 dsi_ctrl_enable() 里无条件写：
      data |= DSI_TRIG_CTRL_TE;                      <- 写死 TE 触发
      data |= DSI_TRIG_CTRL_MDP_TRIGGER(TRIGGER_NONE);
      data |= DSI_TRIG_CTRL_DMA_TRIGGER(TRIGGER_SW);
  cmd mode 下这等价于"等一个永不来的 TE"，导致 v38/v39 的 flip_done 超时。

修复：cmd mode（mode_flags 无 MIPI_DSI_MODE_VIDEO）下改为 MDP 触发，
对齐原厂行为：TE=0、MDP_TRIGGER=MDP、DMA_TRIGGER=SW。video mode 保持原样。

用法： python3 .github/patch_cmdmode_v45.py <内核树根>
安全：锚点必须唯一，否则 FATAL。
"""
import os
import sys

# (相对路径, 唯一锚点, 替换后的文本, 说明)
REPLACES = [
    (
        "drivers/gpu/drm/msm/dsi/dsi_host.c",
        "\tdata = 0;\n"
        "\t/* Always assume dedicated TE pin */\n"
        "\tdata |= DSI_TRIG_CTRL_TE;\n"
        "\tdata |= DSI_TRIG_CTRL_MDP_TRIGGER(TRIGGER_NONE);\n"
        "\tdata |= DSI_TRIG_CTRL_DMA_TRIGGER(TRIGGER_SW);\n"
        "\tdata |= DSI_TRIG_CTRL_STREAM(msm_host->channel);",
        "\tdata = 0;\n"
        "\t/* WB45: 原厂 dump REG_DSI_TRIG_CTRL=0x8000 (TE=0, MDP_TRIGGER=NONE,\n"
        "\t * DMA_TRIGGER=NONE —— MDP 主动推帧/auto refresh，无专用 TE pin)。\n"
        "\t * 主线无条件写 TE 触发，cmd mode 下等于等一个永不来的 TE →\n"
        "\t * pp_done/flip_done 超时（v38/v39 现象）。cmd mode 只去掉 TE，\n"
        "\t * 其余保持主线原样（DMA_TRIGGER=SW 配合 commit 写 TRIG_DMA），\n"
        "\t * video mode 完全不变。 */\n"
        "\tif (flags & MIPI_DSI_MODE_VIDEO)\n"
        "\t\tdata |= DSI_TRIG_CTRL_TE;\n"
        "\tdata |= DSI_TRIG_CTRL_MDP_TRIGGER(TRIGGER_NONE);\n"
        "\tdata |= DSI_TRIG_CTRL_DMA_TRIGGER(TRIGGER_SW);\n"
        "\tdata |= DSI_TRIG_CTRL_STREAM(msm_host->channel);",
        "dsi.trig_ctrl",
    ),
    # 打印最终写入值（含 BLOCK_DMA_WITHIN_FRAME 位），放在 write 之后
    (
        "drivers/gpu/drm/msm/dsi/dsi_host.c",
        "\tdsi_write(msm_host, REG_DSI_TRIG_CTRL, data);",
        "\tpr_info(\"WBLOG dsi.trig_ctrl: video=%d trig=0x%08x cmd_mode=%d\\n\",\n"
        "\t\t!!(flags & MIPI_DSI_MODE_VIDEO), data,\n"
        "\t\t!(flags & MIPI_DSI_MODE_VIDEO));",
        "dsi.trig_ctrl.log",
    ),
]


def apply_one(root, rel, anchor, repl, tag):
    path = os.path.join(root, rel)
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        src = f.read()
    if "WBLOG dsi.trig_ctrl" in src:
        print("  [skip] %s: already patched" % tag)
        return 0
    n = src.count(anchor)
    if n != 1:
        raise SystemExit(
            "FATAL %s: anchor found %d times in %s (need exactly 1)\n--- anchor ---\n%s"
            % (tag, n, rel, anchor)
        )
    out = src.replace(anchor, repl, 1)
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(out)
    print("  [ok]   %s (%s)" % (tag, rel))
    return 1


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: patch_cmdmode_v45.py <kernel-root>")
    root = sys.argv[1]
    total = 0
    for rel, anchor, repl, tag in REPLACES:
        total += apply_one(root, rel, anchor, repl, tag)
    print("patch_cmdmode_v45: %d/%d applied" % (total, len(REPLACES)))
    if total == 0:
        raise SystemExit("FATAL: nothing applied")


if __name__ == "__main__":
    main()

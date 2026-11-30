#!/usr/bin/env python3
"""
qhypstub HVC 路径探针 v6 —— 修正 v5 的标记覆盖漏洞。

v5 漏洞：开机路径也写了 5001/5002 到 0x9f000130。用户强制重启回 LK 时，
qhypstub 每次开机都会重跑开机路径，把上次 boot 尝试写的 HVC 标记覆盖掉。
所以永远只能读到 5002，无法判断 LK 是否真的发了 HVC。

v6 修正：**开机路径完全不写标记**，0x9f000130/134 只由 HVC 路径写。
  这样重启回 LK 后，DDR 里保留的就是上次 boot 尝试留下的最后状态：
    0x57505003  el1_aarch32_sync 向量入口（LK 同步异常进 EL2）
    0x57505004  hvc32 入口，w0 命令字存 0x9f000134
    0x57505005  smc_switch 的 stage-2 设置之前（命令匹配 jump-to-kernel）
  若读到 0x5750500x 之一 → LK 发了 HVC，qhypstub 参与切换；
  若仍是旧值 0x57505002（v5 残留）或未写 → 需要结合基线判断。

三个插入点全部在 stage-2 开启之前（安全，v4/v5 已验证）。
只用 x16/x17；不改系统寄存器（msr 16 不变）；不插在 cmp/分支之间；
锚点断言唯一；向量表 0x800 对齐与 4KB 镜像大小不变。

用法: qhypstub_hvc_probe_v6_patch.py <qhypstub 源码目录>
"""
import sys
import os

MARK_STATUS = 0x9F000130
MARK_ARG = 0x9F000134


def wb_mark(state):
    return (
        "\tmovz\tx16, #0x%04x\n" % (MARK_STATUS & 0xFFFF)
        + "\tmovk\tx16, #0x%04x, lsl #16\n" % ((MARK_STATUS >> 16) & 0xFFFF)
        + "\tmovz\tw17, #0x%04x\n" % (state & 0xFFFF)
        + "\tmovk\tw17, #0x%04x, lsl #16\n" % ((state >> 16) & 0xFFFF)
        + "\tstr\tw17, [x16]\n"
    )


def wb_mark_with_w0(state):
    return (
        wb_mark(state)
        + "\tmovz\tx16, #0x%04x\n" % (MARK_ARG & 0xFFFF)
        + "\tmovk\tx16, #0x%04x, lsl #16\n" % ((MARK_ARG >> 16) & 0xFFFF)
        + "\tstr\tw0, [x16]\n"
    )


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    root = sys.argv[1]
    path = os.path.join(root, "qhypstub.s")
    src = open(path, "r", encoding="utf-8").read()

    assert "WB_HVC_PROBE_V6_PATCHED" not in src, "补丁已应用过"
    assert "movz\tx16" not in src, "源码已使用 x16"
    msr_before = src.count("\tmsr\t")

    def ins_once(anchor, code, where):
        nonlocal src
        assert src.count(anchor) == 1, "锚点不唯一或缺失: %s (count=%d)" % (
            where, src.count(anchor))
        src = src.replace(anchor, code + anchor, 1)

    # 注意：开机路径（not_aarch64/prepare_eret）不写任何标记，避免重启覆盖。
    # 仅在 HVC 路径写，全部在 stage-2 开启之前。
    ins_once("\tmrs\tx15, esr_el2\n\tlsr\tx15, x15, 26",
             wb_mark(0x57505003), "el1_aarch32_sync")
    ins_once("\tmov\tw15, 0x2000000",
             wb_mark_with_w0(0x57505004), "hvc32")
    ins_once("\tmov\tx15, VTCR_EL2_RES1",
             wb_mark(0x57505005), "smc_switch_pre_stage2")

    src = "/* WB_HVC_PROBE_V6_PATCHED */\n" + src

    msr_after = src.count("\tmsr\t")
    assert msr_after == msr_before, "msr 数量变化: %d -> %d" % (msr_before, msr_after)

    open(path, "w", encoding="utf-8").write(src)
    print("WB_HVC_PROBE_V6_PATCHED: 3 处 HVC 标记 -> 0x%08x/0x%08x, msr %d -> %d" %
          (MARK_STATUS, MARK_ARG, msr_before, msr_after))


if __name__ == "__main__":
    main()

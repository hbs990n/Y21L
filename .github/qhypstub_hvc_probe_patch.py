#!/usr/bin/env python3
"""
qhypstub HVC 路径探针 v5 —— 复用已验证的 0x9f000130 日志通道。

背景（v4 已验证）：
  - 0x9f000130 在 EL2 下可写、LK aarch32 可读，是可靠日志通道。
  - 开机路径 not_aarch64(5001) -> prepare_eret(5002) -> eret 正常。
  - v2 黑砖根因 = 标记插在 stage-2 已开启的 smc 0 前后（写内存触发 fault）。

v5 目标：确认 LK 跳内核时到底发的是 HVC 还是 SMC。
  在 HVC 路径的三个点插标记，全部在 stage-2 开启之前（绝对安全）：
    0x57505003  el1_aarch32_sync 向量入口（LK 同步异常进 EL2，多为 HVC）
    0x57505004  hvc32 入口（确认是 HVC），并把命令字 w0 存到 0x9f000134
    0x57505005  smc_switch_aarch64 的 stage-2 设置之前（命令匹配 jump-to-kernel）
  保留开机标记 5001/5002。

判读：
  - 开机后 0x130=5002, 0x134=0xaaaaaaaa -> LK 没发 HVC，走 SMC 直接到 TZ，
    qhypstub 不参与切换，方向要改。
  - 0x130=5003/5004/5005 且 0x134 = 某命令字 -> LK 发了 HVC，qhypstub 参与，
    继续在 smc_switch 深入诊断。

原则：只用 x16/x17（不碰 w0/w15/x15 等原路径寄存器）；不改任何系统寄存器
（msr 数量 16 不变）；不插在 cmp/分支之间；锚点断言唯一；向量表 0x800 对齐
与 4KB 镜像大小不变。

用法: qhypstub_hvc_probe_patch.py <qhypstub 源码目录>
"""
import sys
import os

MARK_STATUS = 0x9F000130   # 状态标记
MARK_ARG = 0x9F000134      # HVC 命令字（w0）


def wb_mark(state):
    """写状态到 0x9f000130，仅用 x16/x17。"""
    return (
        "\tmovz\tx16, #0x%04x\n" % (MARK_STATUS & 0xFFFF)
        + "\tmovk\tx16, #0x%04x, lsl #16\n" % ((MARK_STATUS >> 16) & 0xFFFF)
        + "\tmovz\tw17, #0x%04x\n" % (state & 0xFFFF)
        + "\tmovk\tw17, #0x%04x, lsl #16\n" % ((state >> 16) & 0xFFFF)
        + "\tstr\tw17, [x16]\n"
    )


def wb_mark_with_w0(state):
    """写状态到 0x130，并把当前 w0 命令字存到 0x134（不修改 w0）。"""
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

    assert "WB_HVC_PROBE_PATCHED" not in src, "补丁已应用过"
    assert "movz\tx16" not in src, "源码已使用 x16"
    msr_before = src.count("\tmsr\t")

    def ins_once(anchor, code, where):
        nonlocal src
        assert src.count(anchor) == 1, "锚点不唯一或缺失: %s (count=%d)" % (
            where, src.count(anchor))
        src = src.replace(anchor, code + anchor, 1)

    # --- 开机路径（v4 已验证安全，保留） ---
    ins_once("\tmsr\tsctlr_el1, x0", wb_mark(0x57505001), "not_aarch64")
    ins_once("\tmsr\tspsr_el2, x3", wb_mark(0x57505002), "prepare_eret")

    # --- HVC 路径（全部 stage-2 开启前） ---
    # el1_aarch32_sync 向量入口：LK 的 aarch32 同步异常进 EL2
    ins_once("\tmrs\tx15, esr_el2\n\tlsr\tx15, x15, 26",
             wb_mark(0x57505003), "el1_aarch32_sync")
    # hvc32 入口：确认收到 HVC，记录命令字
    ins_once("\tmov\tw15, 0x2000000",
             wb_mark_with_w0(0x57505004), "hvc32")
    # smc_switch_aarch64 的 stage-2 设置之前：命令匹配 jump-to-kernel
    ins_once("\tmov\tx15, VTCR_EL2_RES1",
             wb_mark(0x57505005), "smc_switch_pre_stage2")

    src = "/* WB_HVC_PROBE_PATCHED */\n" + src

    msr_after = src.count("\tmsr\t")
    assert msr_after == msr_before, "msr 数量变化: %d -> %d" % (msr_before, msr_after)

    open(path, "w", encoding="utf-8").write(src)
    print("WB_HVC_PROBE_PATCHED: 5 处标记 -> 0x%08x/0x%08x, msr %d -> %d" %
          (MARK_STATUS, MARK_ARG, msr_before, msr_after))


if __name__ == "__main__":
    main()

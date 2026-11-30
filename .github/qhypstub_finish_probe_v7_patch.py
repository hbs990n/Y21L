#!/usr/bin/env python3
"""
qhypstub 探针 v7 —— 在 finish_smc_switch_aarch64 关掉 stage-2 之后插标记。

背景：v6 读数是 5005（smc_switch_aarch64 的 stage-2 设置之前），
LK 发了 HVC、qhypstub 走到切换深处，但内核没执行。卡点在
smc 0 -> TZ 切 aarch64 -> el1_aarch64_sync -> finish -> ret 跳内核 之间。

5005 之后是 stage-2 有效区，直接写内存会 Data Abort（v2 黑砖原因）。
但 finish_smc_switch_aarch64 第一条就是 `msr hcr_el2, xzr` 关 stage-2，
之后写内存安全（它自己也在写 .data/execution_state）。

v7 在该处：
  0x57505006 -> 0x9f000130   （证明走到了 finish，链路走通）
  elr_el2(低32位) -> 0x9f000138  （ret 要跳的内核入口地址，验证对不对）

判读：
  读到 5006 + 0x138=0x80080000 附近 -> 链路通、入口对，问题在内核自身
  读到 5006 + 0x138=异常值        -> 链路通但入口错（参数/scm_jump_aarch64_args 问题）
  仍是 5005（无 5006）           -> 卡在 smc 0 / TZ 切换 / el1_aarch64_sync

继承 v6 的三个 HVC 标记（5003/4/5），开机路径不写标记。
只用 x16/x17；不动系统寄存器（msr 数量不变）；向量表 0x800 对齐、4KB 镜像不变。

用法: qhypstub_finish_probe_v7_patch.py <qhypstub 源码目录>
"""
import sys
import os

MARK_STATUS = 0x9F000130
MARK_ARG = 0x9F000134
MARK_ELR = 0x9F000138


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


def wb_finish_probe():
    """finish 关 stage-2 之后：写 5006，并把 elr_el2 低32位存到 0x138。"""
    return (
        wb_mark(0x57505006)
        + "\tmrs\tx17, elr_el2\n"
        + "\tmovz\tx16, #0x%04x\n" % (MARK_ELR & 0xFFFF)
        + "\tmovk\tx16, #0x%04x, lsl #16\n" % ((MARK_ELR >> 16) & 0xFFFF)
        + "\tstr\tw17, [x16]\n"
    )


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    root = sys.argv[1]
    path = os.path.join(root, "qhypstub.s")
    src = open(path, "r", encoding="utf-8").read()

    assert "WB_FINISH_PROBE_V7_PATCHED" not in src, "补丁已应用过"
    assert "movz\tx16" not in src, "源码已使用 x16"
    msr_before = src.count("\tmsr\t")

    def ins_after(anchor, code, where):
        nonlocal src
        assert src.count(anchor) == 1, "锚点不唯一或缺失: %s (count=%d)" % (
            where, src.count(anchor))
        src = src.replace(anchor, anchor + code, 1)

    def ins_before(anchor, code, where):
        nonlocal src
        assert src.count(anchor) == 1, "锚点不唯一或缺失: %s (count=%d)" % (
            where, src.count(anchor))
        src = src.replace(anchor, code + anchor, 1)

    # 继承 v6：开机路径不写标记；三个 HVC 标记都在 stage-2 开启之前。
    ins_before("\tmrs\tx15, esr_el2\n\tlsr\tx15, x15, 26",
               wb_mark(0x57505003), "el1_aarch32_sync")
    ins_before("\tmov\tw15, 0x2000000",
               wb_mark_with_w0(0x57505004), "hvc32")
    ins_before("\tmov\tx15, VTCR_EL2_RES1",
               wb_mark(0x57505005), "smc_switch_pre_stage2")

    # v7 新增：finish 关掉 stage-2(hcr_el2=xzr) + vbar 清零之后插探针。
    ins_after("\tmsr\thcr_el2, xzr\n\tmsr\tvbar_el2, xzr\n",
              wb_finish_probe(), "finish_post_stage2_off")

    src = "/* WB_FINISH_PROBE_V7_PATCHED */\n" + src

    msr_after = src.count("\tmsr\t")
    assert msr_after == msr_before, "msr 数量变化: %d -> %d" % (msr_before, msr_after)

    open(path, "w", encoding="utf-8").write(src)
    print("WB_FINISH_PROBE_V7_PATCHED: 4 处标记(5003/4/5/6) -> 0x%08x, elr->0x%08x, msr %d -> %d" %
          (MARK_STATUS, MARK_ELR, msr_before, msr_after))


if __name__ == "__main__":
    main()

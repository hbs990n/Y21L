#!/usr/bin/env python3
"""
qhypstub 极简探针版 v4 —— 边界探测：与 v3 唯一区别是标记地址。

对照实验设计：
  v3（安全，不黑砖）：2 处标记写在 qhypstub 自身 .data 段 0x864001a8，
                     但 LK 地址空间未映射该段，读它导致 LK 崩溃进 9008。
  v2（黑砖）        ：12 处标记写 0x9f000130，怀疑是插在 stage-2 已开启的
                     位置（smc 0 前后）写内存触发 stage-2 fault。
  v4（本版）        ：完全沿用 v3 的 2 处安全插入点（stage-2 未开的开机必经
                     路径），只把地址换成 LK 能读的 0x9f000130。

判读：
  - 能开机且 LK 能读到 0x57505001/5002 → 地址没问题，v2 黑砖是插入点问题
    （stage-2 区域写内存），诊断思路可行，只需避开 stage-2 区域。
  - 仍黑砖 → 0x9f000130 在 EL2 下确实不可写，需换其他 LK 可读的安全地址。

原则：x16/x17；不改任何系统寄存器（msr 数量 16 不变）；不插在 cmp/分支
之间；不改控制流；锚点断言唯一；向量表 0x800 对齐与 4KB 镜像大小不变。

用法: qhypstub_probe2_patch.py <qhypstub 源码目录>
"""
import sys
import os

MARK_BASE = 0x9F000130


def wb_mark(state):
    """写状态标记到 LK 保留 DDR 诊断窗口 0x9f000130。"""
    return (
        "\tmovz\tx16, #0x%04x\n" % (MARK_BASE & 0xFFFF)
        + "\tmovk\tx16, #0x%04x, lsl #16\n" % ((MARK_BASE >> 16) & 0xFFFF)
        + "\tmovz\tw17, #0x%04x\n" % (state & 0xFFFF)
        + "\tmovk\tw17, #0x%04x, lsl #16\n" % ((state >> 16) & 0xFFFF)
        + "\tstr\tw17, [x16]\n"
    )


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    root = sys.argv[1]
    path = os.path.join(root, "qhypstub.s")
    src = open(path, "r", encoding="utf-8").read()

    assert "WB_PROBE2_PATCHED" not in src, "补丁已应用过"
    assert "movz\tx16" not in src, "源码已使用 x16"
    msr_before = src.count("\tmsr\t")

    def ins_once(anchor, state, where):
        nonlocal src
        assert src.count(anchor) == 1, "锚点不唯一或缺失: %s (count=%d)" % (
            where, src.count(anchor))
        src = src.replace(anchor, wb_mark(state) + anchor, 1)

    # 与 v3 完全相同的 2 个安全插入点（stage-2 未开的开机必经路径）
    ins_once("\tmsr\tsctlr_el1, x0", 0x57505001, "not_aarch64")
    ins_once("\tmsr\tspsr_el2, x3", 0x57505002, "prepare_eret")

    src = "/* WB_PROBE2_PATCHED */\n" + src

    msr_after = src.count("\tmsr\t")
    assert msr_after == msr_before, "msr 数量变化: %d -> %d" % (msr_before, msr_after)

    open(path, "w", encoding="utf-8").write(src)
    print("WB_PROBE2_PATCHED: 2 处标记 -> 0x%08x, msr %d -> %d" %
          (MARK_BASE, msr_before, msr_after))


if __name__ == "__main__":
    main()

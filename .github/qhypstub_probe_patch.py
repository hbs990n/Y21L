#!/usr/bin/env python3
"""
qhypstub 极简安全标记补丁 v3 —— 对照实验用，不做诊断。

目的：验证「修改 qhypstub 任何一点就会黑砖」这个假设是否成立。

与 v2 的关键区别：
  v2 写 DDR 0x9f000130。qhypstub 运行在 EL2，其 stage-1 MMU 状态由 TZ 决定；
  若 EL2 MMU 开启且仅映射 qhypstub 自身的 4KB 页，写 0x9f000130（另一段 DDR）
  会触发 Data Abort -> panic -> 黑砖。这与补丁逻辑无关，是地址选错。

v3 原则：
  1. 标记写到 qhypstub 自己的 .data 段新增变量 wb_probe（adr 取地址，EL2 必然
     映射且可写；qhypstub 自身就 str w1,[x0] 写 execution_state，证明该段可写）。
  2. 只在开机必经路径 not_aarch64 / prepare_eret 各加 1 处，共 2 处。
  3. 只用 x16/x17，不改任何系统寄存器，不插在 cmp/分支之间，不改控制流。
  4. 每个锚点断言唯一（精确 tab 匹配）。
  5. 代码增量极小，向量表 0x800 对齐与 4KB 镜像大小保持不变。

用法: qhypstub_probe_patch.py <qhypstub 源码目录>
"""
import sys
import os


def wb_mark(state):
    """写状态标记到自身 .data 段的 wb_probe 变量。"""
    return (
        "\tadr\tx16, wb_probe\n"
        "\tmovz\tw17, #0x%04x\n" % (state & 0xFFFF)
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

    assert "WB_PROBE_PATCHED" not in src, "补丁已应用过"
    assert "\twb_probe:" not in src
    assert "movz\tx16" not in src, "源码已使用 x16"
    msr_before = src.count("\tmsr\t")

    def ins_once(anchor, state, where):
        nonlocal src
        assert src.count(anchor) == 1, "锚点不唯一或缺失: %s (count=%d)" % (
            where, src.count(anchor))
        src = src.replace(anchor, wb_mark(state) + anchor, 1)

    # 0. 在 .data 段新增标记变量 wb_probe（放在 execution_state 之前）
    anchor_data = ".data\nexecution_state:\n\t.word\t0"
    assert src.count(anchor_data) == 1, "data 锚点不唯一"
    src = src.replace(anchor_data,
                      ".data\nwb_probe:\n\t.word\t0\nexecution_state:\n\t.word\t0", 1)

    # 1. not_aarch64 路径（开机必经）：msr sctlr_el1 之前
    ins_once("\tmsr\tsctlr_el1, x0", 0x57505001, "not_aarch64")

    # 2. prepare_eret 路径（开机必经）：msr spsr_el2 之前
    ins_once("\tmsr\tspsr_el2, x3", 0x57505002, "prepare_eret")

    # 标注
    src = "/* WB_PROBE_PATCHED */\n" + src

    msr_after = src.count("\tmsr\t")
    assert msr_after == msr_before, "msr 数量变化: %d -> %d" % (msr_before, msr_after)

    open(path, "w", encoding="utf-8").write(src)
    print("WB_PROBE_PATCHED: 2 处标记, msr %d -> %d, .data 新增 wb_probe" %
          (msr_before, msr_after))


if __name__ == "__main__":
    main()

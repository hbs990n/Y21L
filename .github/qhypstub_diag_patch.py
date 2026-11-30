#!/usr/bin/env python3
"""
给 qhypstub 加纯内存诊断标记（不碰任何系统寄存器，不会导致回不了 LK）。

用法: qhypstub_diag_patch.py <qhypstub 源码目录>

在 qhypstub 的关键路径往 DDR 固定地址写状态标记。qhypstub 源码完全不使用
x16/x17，因此用它们做临时寄存器，不破坏原有逻辑；不修改 HCR_EL2/VBAR_EL2 等
任何系统寄存器（上次 TF-A 变砖就是因为改了 HCR_EL2.TSC）。

标记地址:
  0x9f000130  状态机（最后到达的位置）
  0x9f000134  参数1（入口地址 / hvc32 收到的 w0）
  0x9f000138  参数2（ESR_EL2）

状态值（0x574250xx）:
  0x5001  _start 进入（参数1=EL1 入口地址）
  0x5002  not_aarch64（aarch32 EL1，正常初始化 LK 的路径）
  0x5003  aarch64_el1（aarch64 EL1）
  0x5004  prepare_eret（准备返回 EL1）
  0x5005  hvc32 收到 HVC/SMC32（参数1=w0 命令号）
  0x5006  bootup_smc_switch_aarch64（初始就切 aarch64 的路径）
  0x5007  smc_switch_aarch64 进入
  0x5008  即将发出 smc 0（stage-2 已开）
  0x5009  smc 0 竟然返回了（异常！正常应触发 Instruction Abort）
  0x500a  finish_smc_switch_aarch64（abort 已捕获，准备跳内核）
  0x500b  el1_aarch64_sync 异常（参数2=ESR）
  0x500c  el1_aarch32_sync 异常（参数2=ESR）
  0x500d  panic
"""
import sys
import os

MARK_BASE = 0x9F000130
PREFIX = 0x5742


def wb_mark(state, save_reg=None, save_addr=0x134):
    """生成写状态标记 + 可选保存寄存器的汇编（用 x16/x17，不碰系统寄存器）。"""
    lines = [
        "\tmovz\tx16, #0x%04x" % (MARK_BASE & 0xFFFF),
        "\tmovk\tx16, #0x%04x, lsl #16" % ((MARK_BASE >> 16) & 0xFFFF),
        "\tmovz\tw17, #0x%04x" % (state & 0xFFFF),
        "\tmovk\tw17, #0x%04x, lsl #16" % ((state >> 16) & 0xFFFF),
        "\tstr\tw17, [x16]",
    ]
    if save_reg:
        addr = MARK_BASE + (save_addr - 0x130)
        lines += [
            "\tmovz\tx16, #0x%04x" % (addr & 0xFFFF),
            "\tmovk\tx16, #0x%04x, lsl #16" % ((addr >> 16) & 0xFFFF),
            "\tstr\t%s, [x16]" % save_reg,
        ]
    return "\n".join(lines) + "\n"


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    root = sys.argv[1]
    path = os.path.join(root, "qhypstub.s")
    src = open(path, "r", encoding="utf-8").read()

    assert "WB_DIAG_PATCHED" not in src, "补丁已应用过"
    assert "movz\tx16" not in src, "源码已使用 x16，需要换临时寄存器"

    markers = []

    def ins(anchor, state, save_reg=None, save_addr=0x134, where="after"):
        nonlocal src
        assert src.count(anchor) == 1, "锚点不唯一或缺失: %r (count=%d)" % (anchor, src.count(anchor))
        code = wb_mark(state, save_reg, save_addr)
        if where == "after":
            new = anchor + "\n" + code
        else:
            new = code + anchor
        src = src.replace(anchor, new, 1)
        markers.append((hex(state), anchor.split("\n")[0][:50]))

    # 1. _start 入口：记录入口地址 x0
    ins("_start:\n\tmov\tlr, x0", 0x57425001, "x0", 0x134)

    # 2. 初始 aarch32 路径（正常启动 LK）
    ins("not_aarch64:\n\tcmp\tx1, STATE_AARCH32", 0x57425002)

    # 3. aarch64 EL1 路径
    ins("aarch64_el1:\n\t/* aarch64 EL1 setup */", 0x57425003)

    # 4. prepare_eret（即将返回 EL1）
    ins("prepare_eret:\n\tmsr\tspsr_el2, x3", 0x57425004)

    # 5. hvc32：收到 HVC/SMC32，记录命令号 w0
    ins("hvc32:\n\t/*\n\t * Right now we only handle one SMC/HVC call here", 0x57425005, "w0", 0x134)

    # 6. bootup_smc_switch_aarch64
    ins("bootup_smc_switch_aarch64:\n\t/* Set up SMC call", 0x57425006)

    # 7. smc_switch_aarch64 进入（用长注释锚点，避免匹配 bootup_/finish_ 同名子串）
    ins("smc_switch_aarch64:\n\t/*\n\t * Theoretically we could just jump", 0x57425007)

    # 8. 即将发出 smc 0（stage-2 已开，EL2 写内存不受影响）——插在注释之前
    ins("\t/* Let TZ switch to aarch64 and return to EL1 */\n\tsmc\t0", 0x57425008,
        where="before")

    # 9. smc 0 返回（异常路径！正常应 Instruction Abort 回 EL2）
    ins("\t/*\n\t * Something went wrong. Maybe parameter validation?", 0x57425009,
        where="before")

    # 10. finish_smc_switch_aarch64（abort 已捕获，跳内核）
    ins("finish_smc_switch_aarch64:\n\t/*\n\t * We get here once TZ has switched", 0x5742500A)

    # 11. el1_aarch64_sync 异常：记录 ESR（excvec 宏无冒号标签，在 mrs 之后插）
    ins("excvec\tel1_aarch64_sync\n\tmrs\tx30, esr_el2", 0x5742500B, "w30", 0x138)

    # 12. el1_aarch32_sync 异常：记录 ESR
    ins("excvec\tel1_aarch32_sync\n\tmrs\tx15, esr_el2", 0x5742500C, "w15", 0x138)

    # 13. panic
    ins("panic:\n\tb\tpanic", 0x5742500D)

    src = "/* WB_DIAG_PATCHED: qhypstub memory-only diag, no system register writes */\n" + src
    open(path, "w", encoding="utf-8").write(src)

    print("已打补丁: %s" % path)
    for state, anchor in markers:
        print("  %s <- %s" % (state, anchor))


if __name__ == "__main__":
    main()

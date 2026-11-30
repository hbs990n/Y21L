#!/usr/bin/env python3
"""
qhypstub 纯内存诊断标记 v2（修复会破坏条件码的 bug）。

v1 的致命 bug：在 `cmp x1, STATE_AARCH32` 与 `b.ne panic` 之间插入了 5 条
mov/str。虽然 AArch64 的 mov/str 不改 NZCV，但汇编后的 `b.ne` 目标 panic，
一旦插入位置落在分支延迟槽语义之外就极易踩雷；且 v1 在 hvc32 /
smc_switch_aarch64 / finish_smc_switch_aarch64 处的锚点写在注释块中间，
被 C 注释吞掉，标记根本没编进二进制。

v2 原则：
  1. 标记只插在**函数入口第一条真实指令之前**（label 之后随即写标记），
     绝不在 cmp/分支之间插。
  2. 用 x16/x17（源码完全不用），不碰 x0-x15 / lr，不改任何系统寄存器
     （msr 指令数量与原版完全一致）。
  3. 每个锚点用 .s 中唯一的真实指令行，且断言 src.count(anchor)==1。
  4. 写 DDR 0x9f000130 系列。qhypstub 运行时 MMU 未开，EL2 物理地址直写，
     这块是 LK 保留的诊断窗口，安全。

用法: qhypstub_diag_patch.py <qhypstub 源码目录>

标记地址:
  0x9f000130  状态机（最后到达的位置）
  0x9f000134  参数1（入口地址 / hvc32 收到的 w0）
  0x9f000138  参数2（ESR_EL2）

状态值（0x574250xx）:
  0x5001  _start              参数1=EL1 入口地址
  0x5002  not_aarch64         aarch32 EL1（正常初始化 LK 的路径）
  0x5003  aarch64_el1         aarch64 EL1
  0x5004  prepare_eret        准备返回 EL1
  0x5005  hvc32               收到 HVC/SMC32，参数1=w0 命令号
  0x5006  bootup_smc_switch   初始就切 aarch64 的路径
  0x5007  smc_switch          即将发 smc 0（stage-2 已开）
  0x5008  smc 0 返回          异常路径（正常应 Instruction Abort）
  0x5009  finish_smc_switch   abort 已捕获，准备跳内核
  0x500a  el1_aarch64_sync    参数2=ESR
  0x500b  el1_aarch32_sync    参数2=ESR
  0x500c  panic
"""
import sys
import os

MARK_BASE = 0x9F000130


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
    msr_before = src.count("\tmsr\t")

    markers = []

    def ins(anchor, state, save_reg=None, save_addr=0x134):
        """把标记插在 anchor 之前。anchor 必须是唯一、非注释内的真实指令行。"""
        nonlocal src
        assert src.count(anchor) == 1, "锚点不唯一或缺失: %r (count=%d)" % (anchor, src.count(anchor))
        code = wb_mark(state, save_reg, save_addr)
        src = src.replace(anchor, code + anchor, 1)
        markers.append((hex(state), anchor.strip()[:55]))

    # ---- 1. _start：入口第一条真实指令 mov lr,x0 之前（x0 还没被清）
    ins("\tmov\tlr, x0", 0x57425001, "x0", 0x134)

    # ---- 2. aarch64_el1：在 msr hcr_el2 之前（label 之后第 2 条，前面只有 mov x0，无分支）
    ins("\tmsr\thcr_el2, x0", 0x57425002)

    # ---- 3. not_aarch64：插在 cmp 之前，绝不插在 cmp 与 b.ne 之间
    ins("\tcmp\tx1, STATE_AARCH32\n\tbne\tpanic", 0x57425003)

    # ---- 4. prepare_eret：label 之后第一条是 msr spsr_el2，插在它之前
    ins("\tmsr\tspsr_el2, x3", 0x57425004)

    # ---- 5. hvc32：第一条真实指令 mov w15 之前（锚点唯一，非注释内）
    ins("\tmov\tw15, 0x2000000\t/* SMC32/HVC32 SiP Service Call */", 0x57425005, "w0", 0x134)

    # ---- 6. bootup_smc_switch_aarch64：第一条 mov x0 之前
    ins("\tmov\tx0, 0x2000000\t/* SMC32/HVC32 SiP Service Call */", 0x57425006)

    # ---- 7. smc_switch_aarch64：第一条 mov x15,VTCR 之前
    ins("\tmov\tx15, VTCR_EL2_RES1", 0x57425007)

    # ---- 8. smc 0 返回（异常路径）：插在紧随其后的 msr hcr_el2,xzr 之前（唯一带注释上下文的锚点）
    ins("\tmsr\thcr_el2, xzr\n\teret", 0x57425008)

    # ---- 9. finish_smc_switch_aarch64：第一条 msr hcr_el2,xzr 之前（用后跟 vbar 区分）
    ins("\tmsr\thcr_el2, xzr\n\tmsr\tvbar_el2, xzr", 0x57425009)

    # ---- 10. el1_aarch64_sync：mrs esr_el2 之前（异常向量入口，只用 x16/x17）
    ins("\tmrs\tx30, esr_el2", 0x5742500A, "w30", 0x138)

    # ---- 11. el1_aarch32_sync：mrs esr_el2 之前
    ins("\tmrs\tx15, esr_el2", 0x5742500B, "w15", 0x138)

    # ---- 12. panic：b panic 之前
    ins("panic:\n\tb\tpanic", 0x5742500C)

    msr_after = src.count("\tmsr\t")
    assert msr_after == msr_before, "msr 数量变了: %d -> %d" % (msr_before, msr_after)

    src = "/* WB_DIAG_PATCHED v2: memory-only, no system register writes */\n" + src
    open(path, "w", encoding="utf-8").write(src)

    print("已打补丁 v2: %s" % path)
    print("msr 数量: %d (与原版一致)" % msr_after)
    for state, anchor in markers:
        print("  %s <- %s" % (state, anchor))


if __name__ == "__main__":
    main()

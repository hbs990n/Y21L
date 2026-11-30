#!/usr/bin/env python3
"""给 tfalkstub 的 SCM 交接路径加 DDR 诊断标记。

用法: python3 tfalkstub_diag_patch.py <tfalkstub-dir>

标记布局（物理地址，MMU 关闭时直写）：
  0x9f000110  主状态 0x5742b001..009
  0x9f000114  收到的 SMC 命令字 (w0)
  0x9f000118  smc_switch_aarch64 收到的 param 物理地址 (x2)
  0x9f00011c  param.el1_elr 低 32 位（内核入口）
  0x9f000120  param.el1_x0  低 32 位（DTB 地址）

主状态：
  001 tfalkstub _start 执行
  002 进入 smc32（aarch32 SMC trap）
  003 进入 smc32_sip（SiP 命令）
  004 命中 0x010f switch_aarch64
  005 w1 参数校验通过
  006 w3 校验通过，准备跳转（同时记录 param/入口/DTB）
  007 smc_invalid（参数不匹配）
  008 非 SiP SMC 转发给 EL3
  009 aarch32 sync 里遇到非 SMC 异常（panic 前）
"""
import sys
from pathlib import Path

MARK = 0x9F000110


def mark_store(state, extra=None):
    """生成一段写标记+可选附加值的汇编。使用 x9/x10/x11 临时寄存器。"""
    lines = [
        "\tmovz\tx9, #0x%04x" % (MARK & 0xFFFF),
        "\tmovk\tx9, #0x%04x, lsl #16" % ((MARK >> 16) & 0xFFFF),
        "\tmovz\tw10, #0x%04x" % (state & 0xFFFF),
        "\tmovk\tw10, #0x%04x, lsl #16" % ((state >> 16) & 0xFFFF),
        "\tstr\tw10, [x9]",
    ]
    if extra:
        off, src, width = extra
        if off:
            lines.append("\tadd\tx10, x9, #%d" % off)
        else:
            lines.append("\tmov\tx10, x9")
        lines.append("\tstr\t%s, [x10]" % src)
    return "\n".join(lines) + "\n"


def ring_log():
    """每次 smc32 入口记录：SMC 计数器、最近命令、HCR_EL2、VBAR_EL2。

    布局：
      0x9f000124  HCR_EL2 低 32 位（检查 TSC bit19 是否还在）
      0x9f000128  VBAR_EL2 低 32 位（检查向量表是否还在）
      0x9f00012c  SMC 调用计数
      0x9f000130..14c  最近 8 次 SMC 命令字（环形）
    """
    return (
        "\t/* WB_STUB_DIAG: SMC ring log + EL2 state */\n"
        "\tmovz\tx9, #0x012c\n"
        "\tmovk\tx9, #0x9f00, lsl #16\n"
        "\tldr\tw10, [x9]\n"
        "\tand\tw11, w10, #7\n"
        "\tlsl\tw11, w11, #2\n"
        "\tadd\tw10, w10, #1\n"
        "\tstr\tw10, [x9]\n"
        "\tmovz\tx12, #0x0130\n"
        "\tmovk\tx12, #0x9f00, lsl #16\n"
        "\tadd\tx12, x12, x11\n"
        "\tstr\tw0, [x12]\n"
        "\tmovz\tx12, #0x0124\n"
        "\tmovk\tx12, #0x9f00, lsl #16\n"
        "\tmrs\tx10, hcr_el2\n"
        "\tstr\tw10, [x12]\n"
        "\tmrs\tx10, vbar_el2\n"
        "\tadd\tx12, x12, #4\n"
        "\tstr\tw10, [x12]\n"
    )


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: tfalkstub_diag_patch.py <tfalkstub-dir>")
    path = Path(sys.argv[1]) / "tfalkstub.s"
    src = path.read_text()
    if "WB_STUB_DIAG_PATCHED" in src:
        print("already patched")
        return

    # 1. 头文件注释标记
    old = "/* SMC Calling Convention bits */"
    new = ("/* WB_STUB_DIAG_PATCHED: DDR diag markers for 32->64 handoff */\n"
           ".equ\tWB_STUB_MARK,\t0x9f000110\n\n"
           "/* SMC Calling Convention bits */")
    assert old in src, "anchor 1 not found"
    src = src.replace(old, new, 1)

    # 2. _start 入口
    old = "_start:\n\t/* Set exception vector table"
    new = "_start:\n" + mark_store(0x5742B001) + "\t/* Set exception vector table"
    assert old in src, "anchor 2 not found"
    src = src.replace(old, new, 1)

    # 3. smc32 入口：记录 func（w0）+ SMC 环形日志
    old = "smc32:\n\t/* Increment address"
    new = ("smc32:\n" + mark_store(0x5742B002, (4, "w0", 32)) +
           ring_log() + "\t/* Increment address")
    assert old in src, "anchor 3 not found"
    src = src.replace(old, new, 1)

    # 4. smc32_sip 入口：记录 func（w0，覆盖）
    old = "smc32_sip:\n\t/* Emulate some"
    new = ("smc32_sip:\n" + mark_store(0x5742B003, (4, "w0", 32)) +
           "\t/* Emulate some")
    assert old in src, "anchor 4 not found"
    src = src.replace(old, new, 1)

    # 5. switch_aarch64 入口
    old = "smc_switch_aarch64:\n\tcmp\tw1, 0x12"
    new = ("smc_switch_aarch64:\n" + mark_store(0x5742B004) +
           "\tcmp\tw1, 0x12")
    assert old in src, "anchor 5 not found"
    src = src.replace(old, new, 1)

    # 6. w1 校验通过后（第二个 cmp 之前）
    old = "\tbne\tsmc_invalid\n\tcmp\tw3, (10 * 8)"
    new = ("\tbne\tsmc_invalid\n" + mark_store(0x5742B005, (8, "w1", 32)) +
           "\tcmp\tw3, (10 * 8)")
    assert old in src, "anchor 6 not found"
    src = src.replace(old, new, 1)

    # 7. w3 校验通过后，跳转前：记录 param 地址 + 内核入口 + DTB
    pre = ("\t/*\n\t * First, cleanup some EL2 configuration registers.")
    diag = (
        "\t/* WB_STUB_DIAG: record handoff parameters before jump */\n"
        "\tmovz\tx9, #0x0110\n"
        "\tmovk\tx9, #0x9f00, lsl #16\n"
        "\tmovz\tw10, #0xb006\n"
        "\tmovk\tw10, #0x5742, lsl #16\n"
        "\tstr\tw10, [x9]\n"
        "\tadd\tx10, x9, #8\n"
        "\tstr\tw2, [x10]\n"                 # 0x118 param addr
        "\tldr\tw11, [x2, #72]\n"            # el1_elr @ offset 72
        "\tadd\tx10, x9, #12\n"
        "\tstr\tw11, [x10]\n"                # 0x11c kernel entry low32
        "\tldr\tw11, [x2, #0]\n"             # el1_x0 @ offset 0 (dtb)
        "\tadd\tx10, x9, #16\n"
        "\tstr\tw11, [x10]\n"                # 0x120 dtb low32
    )
    assert pre in src, "anchor 7 not found"
    src = src.replace(pre, diag + pre, 1)

    # 8. smc_invalid
    old = "smc_invalid:\n\tmov\tx0, SMCCC_INVALID_PARAMETER"
    new = ("smc_invalid:\n" + mark_store(0x5742B007) +
           "\tmov\tx0, SMCCC_INVALID_PARAMETER")
    assert old in src, "anchor 8 not found"
    src = src.replace(old, new, 1)

    # 9. 非 SiP SMC 转发：转发后重新启用 SMC trap（TF-A 可能清掉 HCR_EL2.TSC）。
    #    必须保存/恢复 x0（SMC 返回值），否则 PSCI 版本等信息会丢。
    old = "\t/* Try forwarding to TZ */\n\tsmc\t0\n\teret"
    new = (mark_store(0x5742B008) +
           "\t/* Try forwarding to TZ */\n\tsmc\t0\n"
           "\t/* WB_STUB_DIAG: re-enable SMC trap after EL3 return */\n"
           "\tmov\tx9, x0\n"
           "\tmov\tx10, HCR_EL2_TSC\n"
           "\tmsr\thcr_el2, x10\n"
           "\tmov\tx0, x9\n"
           "\teret")
    assert old in src, "anchor 9 not found"
    src = src.replace(old, new, 1)

    # 10. aarch32 sync 非 SMC 异常（panic 前）
    old = "\tcmp\tx15, 0b010010\t/* HVC instruction (aarch32) */"
    new = mark_store(0x5742B009) + old
    assert old in src, "anchor 10 not found"
    src = src.replace(old, new, 1)

    path.write_text(src)
    print("patched", path)


if __name__ == "__main__":
    main()

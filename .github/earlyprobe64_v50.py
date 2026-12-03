#!/usr/bin/env python3
"""ARM64 早期探针 v50 = v18 全部 + 缺页栈降噪。

v50 原因：v18 对所有用户态 data abort 都 dump_stack，wb2 填充 1.6MB 帧缓冲时
每页两次缺页（翻译->权限），794 次 × 11 行把 kmsg 环形区刷爆，把面板驱动的
WB39/WB47/WB49 日志全部挤掉。v50 只改打印条件：内核态 abort 永远打印；
用户态普通缺页只打印前 24 次（启动阶段故障诊断仍保留），之后静默。
DDR 切片写入（0x9f0005a0..0x5c0）不变，LK 侧读取不受影响。

原始说明：ARM64 早期探针 v18 = v17 全部 + abort 符号化调用栈（%pS/dump_stack 进 klog）。

v17 实测（决定性）：DIE hook 第一次命中，ESR=0x96000010 (DFSC=0x10 synchronous
external abort)，FAR=0xff5fd008，abort hook(v11 @0x300) 也命中且 seq=1（只有一次），
PC 低16=0x3c5c（两处一致），但高16读到 0xe8be/0x431e 互相矛盾 -> 高16位污染。
历史环全是 clk prepare/enable，最后 0x71。PON 全 PS_HOLD，五个 restart 标记全空。
=> 内核在 initcall 过程中访问 0xff5fd008 触发同步外部 abort，进 die()，
   然后被外部 PS_HOLD 复位 -> 循环重启。

v18 目标：把"是谁访问的"钉死。改动只有一处：do_mem_abort() hook 里
  1) PC/FAR/ESR 各按 4 个 16 位切片写 0x9f0005a0..0x9f0005bc（完整 64 位）；
  2) pr_alert("WB64_FAULT far=%pS pc=%pS\n") 用 %pS 直接符号化写进 klog 环形区，
     printk hook 会把文本留在 DDR，复位后一次读全，绕开地址位污染。
  3) dump_stack() 把调用栈也打进 klog。

原始说明：ARM64 早期探针 v17 = v16 全部 + 步骤历史环形缓冲（解决"最后一步"信息不足）。

v16 实测：0x560 最后步骤=0x71（clk_core_enable 里 ops->enable 返回），
时钟名槽 0x568 却是 "(null)"（嵌套的 NULL parent 调用覆盖了名字），
SError 未命中（0x580 全 0），restart 路径仍全空，PANP/DIE 也未命中。
由于 clk 使能调用很多，"最后一个步骤码"无法还原它之前的路径，
也无法判断是否走到过 0x41-0x44 / 0x60-0x66。

v17 关键改动：WB64_MARK 每次写 0x9f000560/564 之外，还写一份 64 项环形历史：
  0x9f008800 = 写计数（低 6 位为下一槽号），
  0x9f008804 + i*8 = 步骤码，+4 = CNTPCT 低16。
读回最近 64 步即可看到挂死前的完整顺序，不再靠单个寄存器猜。
另修正 msm_power 状态槽 0x574 与时钟名 0x568..0x574 的覆盖冲突 -> 0x594。
新增步骤：0x4a/4b/4c(mem/ioremap)、0x69/6a(console_lock)、0x6c(set_mctrl)、
0x72/73(clk prepare)、0x74(prep_enable)、0x76/77(dev_pm_opp_set_rate)。

原始说明：ARM64 早期探针 v16 = v15 全部 + uart_add_one_port / clk_enable / SError 细粒度打点。

v15 实测结论（2026-12-01）：最后步骤 0x12（即将进 uart_add_one_port），
0x13/0x21 都没写；klog 里 uart_report_port 的 "ttyMSM0 at MMIO..." 已打印。
=> 卡在 uart_configure_port() 里 report 之后、console setup 之前，
   即 uart_change_pm(ON)->msm_power(clk 使能/opp) 或 set_mctrl 写寄存器。

v16 新增打点（全部写 0x9f000560 的步骤码，0x9f000564 时刻）：
  0x41..0x44  msm_power: 入口 / opp_set_rate 后 / core clk 后 / iface clk 后
  0x45        msm_set_mctrl 入口
  0x47..0x49  msm_console_setup: 入口 / init_clock 后 / uart_set_options 后
  0x60..0x66  serial_core uart_configure_port: config 后 / report 后 /
              change_pm 前 / change_pm 后 / set_mctrl 后 /
              register_console 前 / register_console 后
  0x70/0x71   clk_core_enable: 入口 / ops->enable 返回后，同时把时钟名写
              0x9f000568..0x56c（8 字节），直接看出卡在哪个 clock
  0x80        SError 入口，0x9f000580..0x590 存 "SERR"/ESR/PC。
所有 WB64_MARK 都加了 slab_is_available() 守卫，避免早期线性映射未建立时写 DDR 撞 fault。

原始说明：ARM64 早期探针 v15 = v14 全部 + msm_serial probe 分步进度标记。

v14 实测结论（2026-12-01，第三轮）：initcall 一路走到 WBIC 414 msm_serial_init
（dt=2950ms），串口驱动打印了
    msm_serial 78b0000.serial: msm_serial: detected port #0
    msm_serial 78b0000.serial: uartclk = 7372800
之后内核再无任何输出，随后被外部 PS_HOLD 复位（PON 8 槽全是 WARM_RESET1=0x02，
kernel_restart/emergency_restart/kernel_power_off/do_msm_poweroff 标记全未写）。
=> 卡点就在 msm_serial_probe() 后半段：uart_add_one_port -> msm_startup ->
   msm_init_clock(dev_pm_opp_set_rate / clk_prepare_enable x2 / mnd regs) /
   dma 申请 / request_irq。

v15 只做一件事：在 msm_serial.c 里插 WB64_MARK(step)，写
    0x9f000560 = 0x4d4b0000|step   （最后到达的步骤）
    0x9f000564 = CNTPCT 低 16 位   （到达该步骤时的时刻，用于看是否"停住不动"）
步骤码：0x11 uartclk 打完 / 0x12 进 uart_add_one_port 前 / 0x13 uart_add_one_port 返回
        0x21 进 msm_init_clock / 0x22 opp_set_rate 后 / 0x23 core clk 后
        0x24 iface clk 后 / 0x25 mnd regs 后
        0x31 msm_startup 入口 / 0x32 msm_init_clock 返回 / 0x33 tx dma 后
        0x34 rx dma 后 / 0x35 request_irq 后 / 0x36 startup 成功返回
读回 0x560 就知道挂死在哪个子步骤。

原始说明：ARM64 早期探针 v14 = v13 全部 + initcall 逐条打日志（%pS 带符号名）。

v14 相对 v13 的唯一改动：在 do_one_initcall 的 wb64_ic_probe 里加一行
    pr_info("WBIC %u %pS dt=%ums\n", seq, fn, dt_ms);
printk 钩子会把它们写进 klog 环形区，所以复位后读回的日志里每条 initcall
都有符号名。最后一条 "WBIC" 就是"进去了但没回来"的那个 initcall，
不用再靠 16 位切片猜地址（v13 那次读到 fn 低16=0x5d18 只能靠 System.map 反推）。

v13 实测结论（2026-12-01）：klog 抓到 174 条 printk，最后一条是
"msm_serial: driver initialized"，最后进入的 initcall 低16=0x5d18
= qcom_iommu_init（System.map: ffff800080e85d18），dt=766ms；
PON 环形 8 槽全是 WARM_RESET1=0x02(PS_HOLD)，且 kernel_restart /
emergency_restart / kernel_power_off / do_msm_poweroff 标记一个都没写
=> 内核没走任何 restart/poweroff 路径，是 TZ/RPM 侧硬拉 PS_HOLD。
嫌疑：qcom IOMMU 的 probe 碰了 TZ/XPU 保护的寄存器，被 TZ 直接复位 APSS。

原始说明：ARM64 早期探针 v13 = v12 全部 + 线性映射守卫 + 复位路径探针。

v13 相对 v12 的两处改动：

1) v12 的 klog hook 写 0x9f000600 用的是 __va()，但内核第一个
   pr_notice("%s", linux_banner) 发生在 setup_arch/paging_init 之前，
   此时线性映射还不存在 -> translation fault -> do_mem_abort -> die ->
   探针再次 __va -> 递归挂死。实测现象完全吻合：内核一进去就卡住不复位、
   klog 全空、abort/PANP/DIE 全未写。
   v13 用 slab_is_available() 守卫（paging_init 之后才为真），并写
   0x510 'KARM' 记录 hook 是否真的放行过、0x514 放行后计数。

2) 新增复位路径探针（0x520-0x548），一锤定音判"内核主动 restart"还是
   "TZ/RPM 外部拉 PS_HOLD"：
     0x510 'KARM'  klog hook 首次放行         0x514 hook 放行后计数
     0x520 'KRST'  kernel_restart 入口        0x524/0x528 LR[15:0]/[31:16]
     0x52c 'KORB'  orderly_reboot 入口
     0x530 'KEMG'  emergency_restart 入口
     0x534 'KPWF'  kernel_power_off 入口
     0x540 'PSMP'  do_msm_poweroff 入口       0x544/0x548 LR[15:0]/[31:16]
   另有新鲜度时间戳：0x1f0 (setup_arch 之后 CNTPCT 低16)、
   0x1f4 (mm_core_init 之后 CNTPCT 低16)，每次启动都不同，用来证明
   "本轮内核确实跑到了这里"。

原始说明：ARM64 早期探针 v11 = v10 全部 + 底层 data-abort 现场(do_bad_area hook)。

背景：v9/v10 的 die() hook 抓 oops 现场不稳定(v9 抓到 ESR=0x96000010 external
abort，v10 hook 没触发)——怀疑 die() 太晚，硬复位抢先，或读数残留污染。
v11 把现场抓取前移到内核态 data abort 的唯一统一分发点 do_mem_abort(far, esr, regs)，
这是最早能拿到故障物理地址(FAR)和异常码(ESR)的 C 入口，覆盖所有 fault 类型
(注意 do_bad_area 不覆盖 external abort——那类走 do_sea，必须注入 do_mem_abort)。

v11 新增(mm/fault.c, do_mem_abort 函数入口, MMU on)：
    0x300     启动轮次标记(primary_entry 里每次 +1，区分本轮 vs DDR 残留)
    0x304     abort 计数(每次 do_bad_area +1)
    0x308/30c FAR 故障地址 [15:0]/[31:16]  <- 关键：MSM8916 上=物理地址，直接对 dts reg
    0x310/314 ESR 异常码   [15:0]/[31:16]
    0x318/31c PC 故障指令  [15:0]/[31:16]  <- 反查是哪个驱动/函数
    0x320     abort 标记 0x42414254 ('TBAB')
  所有 64 位值按 16 位切片写，抗 DDR 高16位污染。

判读：若 0x320=0x42414254 且 0x304>0 => 内核确实走了 data abort；
      0x308/30c 拼出故障物理地址，对照 dts reg 定位被 XPU/TZ 拒绝的外设。
      若 0x320 仍是 0xaaaaaaaa => 复位不经过任何内核 abort，TZ 直接硬复位坐实。

============================= v10 原始说明 =============================
ARM64 早期探针 v10 = v9 全部 + oops 现场(FAR/PC/LR/ESR/时间戳)，按 16 位切片抗污染。

背景：v9 关狗后首次抓到 PANP+DIE 两个 hook 都触发(ESR=0x96000010
Synchronous external abort)，说明真凶是被看门狗掩盖的内核 oops。
已知 DDR 探针槽"高16位少数bit翻转、低16位可靠"，所以 v10 把 64 位现场值
拆成 16 位一片、每片写入独立槽的低 16 位，读回时再拼回 => 全字段可靠。

v10 新增(oops 现场，MMU on，C 代码写 __va)：
  die() hook (0x9f0001b4 = 0x44494521 'DIE!' 标记，和 v9 一致):
    0x1b8/1bc  PC    [15:0]/[31:16]    -> 反查出错函数
    0x1c0      err   [15:0]            (ESR 低16，0x0010=external abort)
    0x1c4/1c8  FAR   [15:0]/[31:16]    -> 故障地址(MSM8916 上=物理地址低32)，直接对 dts reg
    0x1d0/1d4  LR    [15:0]/[31:16]    -> 反查调用者
    0x1d8      PSTATE[15:0]
    0x1dc/1e0  DIE 时间戳 [15:0]/[31:16]
  vpanic() hook (0x9f0001b0 = 0x50414e50 'PANP' 标记，和 v9 一致):
    0x1e4/1e8  PANIC 时间戳 [15:0]/[31:16]
    0x1ec      PANIC 计数器低16
  => 比较 DIE 与 PANIC 时间戳判断谁先触发；FAR 低16/中16 拼出故障物理地址。

其余(v9 保留)：关狗 WDT0_EN@0xb017008=0、initcall CNTPCT 时间戳、vpanic 文本->0x200。
探针地址不冲突：v8/v9 用 0x000-0x1c0 + 0x230-0x258，v10 用 0x1c0-0x1ec(复用 0x1c0。
原 err 也在 0x1c0，v10 改为只存低16，语义兼容)，HYP 用 0x130-0x138。
实现要点同 v9：MMU off 只写物理地址，仅用 x9/x10/x11(primary_entry 全程不碰)。
"""
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'mlinux64'
hp = root + '/arch/arm64/kernel/head.S'
mp = root + '/init/main.c'
h = open(hp).read()
m = open(mp).read()

if 'WB64P' in h:
    print('head.S: WB64P probe already present, skip')
    sys.exit(0)


def phys_mark(tag, imm, addr):
    """MMU off：x9 = 0x9f000000，str w10,[x9,#off]"""
    off = addr & 0xffff
    assert 0x100 <= off <= 0xfff, hex(off)
    return '''\t/* WB64P %s -> 0x%08x */
\tmov\tx9, #0x9f00
\tlsl\tx9, x9, #16
\tmov\tw10, #0x%04x
\tstr\tw10, [x9, #0x%03x]
\tdsb\tsy
''' % (tag, addr, imm, off)


def va_mark(tag, imm, addr):
    """MMU on：x9 = kimage_voffset, x10 = __va(0x9f000000), str w11"""
    off = addr & 0xffff
    return '''\t/* WB64P %s -> 0x%08x (MMU on, via kimage_voffset) */
\tadr_l\tx9, kimage_voffset
\tldr\tx9, [x9]
\tmov\tx10, #0x9f00
\tlsl\tx10, x10, #16
\tadd\tx10, x10, x9
\tmov\tw11, #0x%04x
\tstr\tw11, [x10, #0x%03x]
\tdsb\tsy
''' % (tag, addr, imm, off)


def insert_after_once(src, anchor, text, label):
    n = src.count(anchor)
    if n != 1:
        print('ERROR: %s anchor count = %d (need 1): %r' % (label, n, anchor[:80]))
        sys.exit(1)
    return src.replace(anchor, anchor + '\n' + text, 1)


def insert_before_once(src, anchor, text, label):
    n = src.count(anchor)
    if n != 1:
        print('ERROR: %s anchor count = %d (need 1): %r' % (label, n, anchor[:80]))
        sys.exit(1)
    return src.replace(anchor, text + '\n' + anchor, 1)


# ---- MARK0 ----
a0 = 'SYM_CODE_START(primary_entry)\n'
if h.count(a0) != 1:
    print('ERROR: primary_entry anchor count=%d' % h.count(a0)); sys.exit(1)
if 'WB_MARK0' not in h:
    m0 = '''\t/* WB_MARK0: stext first instruction */
\tmov\tx9, #0x9f00
\tlsl\tx9, x9, #16
\tmov\tw10, #0xa0c0
\tstr\tw10, [x9]
\tdsb\tsy
'''
    h = h.replace(a0, a0 + m0 + phys_mark('A010', 0xa010, 0x9f000108), 1)
else:
    marker = '\tdsb\tsy\n'
    pos = h.find('WB_MARK0')
    if pos < 0:
        print('ERROR: WB_MARK0 text not found'); sys.exit(1)
    end = h.find(marker, pos)
    if end < 0:
        print('ERROR: WB_MARK0 dsb not found'); sys.exit(1)
    end += len(marker)
    h = h[:end] + phys_mark('A010', 0xa010, 0x9f000108) + h[end:]

# ---- v9 新增：关 APSS watchdog（插在 record_mmu_state 之前，即 MARK0/A010 之后）----
# 只用 x9(探针页)/x10(数据)/x11(WDT base)，primary_entry 全程不碰这三个。
# WDT0_EN 在 base+0x08（WDT0_RST=+0x04, WDT0_EN=+0x08, 见 watchdog_v2.c）。
wdt_disable = '''\t/* WB64_WDT v9: disable APSS watchdog @ 0xb017008 (WDT0_EN) */
\tmov\tx9, #0xb017
\tlsl\tx9, x9, #12
\tldr\tw10, [x9, #8]
\tmov\tx11, #0x9f00
\tlsl\tx11, x11, #16
\tstr\tw10, [x11, #0x250]
\tmov\tw10, #0
\tstr\tw10, [x9, #8]
\tdsb\tsy
\tldr\tw10, [x9, #8]
\tstr\tw10, [x11, #0x254]
\tmov\tw10, #0x4447
\tstr\tw10, [x11, #0x258]
\tdsb\tsy
'''
h = insert_before_once(h, '\tbl\trecord_mmu_state\n', wdt_disable, 'WB64_WDT')

# v11 新增：启动轮次标记 0x300，每次 primary_entry 执行 +1（读-改-写物理地址）。
# 用途：DDR 低区不清零，abort 现场可能是上轮残留；读日志时对比 0x300 是否递增、
#       并结合 abort 槽里的轮次快照(0x324)判断现场是否属于本轮。
boot_seq = '''\t/* WB64_BOOTSEQ v11: increment boot counter at 0x300 */
\tmov\tx9, #0x9f00
\tlsl\tx9, x9, #16
\tldr\tw10, [x9, #0x300]
\tadd\tw10, w10, #1
\tstr\tw10, [x9, #0x300]
\tdsb\tsy
'''
h = insert_before_once(h, '\tbl\trecord_mmu_state\n', boot_seq, 'WB64_BOOTSEQ')

# A011: record_mmu_state 返回
h = insert_after_once(h,
    '\tbl\trecord_mmu_state\n',
    phys_mark('A011', 0xa011, 0x9f00010c), 'A011 record_mmu_state')

# A012: preserve_boot_args 返回
h = insert_after_once(h,
    '\tbl\tpreserve_boot_args\n',
    phys_mark('A012', 0xa012, 0x9f000110), 'A012 preserve_boot_args')

# A013: __pi_create_init_idmap 返回
h = insert_after_once(h,
    '\tbl\t__pi_create_init_idmap\n',
    phys_mark('A013', 0xa013, 0x9f000114), 'A013 create_init_idmap')

# A014: init_kernel_el 之前。注意必须插在 "1:" 标签**之后**
a14 = '1:\tmov\tx0, x19\n\tbl\tinit_kernel_el'
if h.count(a14) != 1:
    print('ERROR: A014 anchor count=%d' % h.count(a14)); sys.exit(1)
h = h.replace(a14,
    '1:\n' + phys_mark('A014', 0xa014, 0x9f000118) +
    '\tmov\tx0, x19\n\tbl\tinit_kernel_el', 1)

# A015: init_kernel_el 返回（eret 到 EL1）
a15 = '\tbl\tinit_kernel_el\t\t\t// w0=cpu_boot_mode\n\tmov\tx20, x0\n'
if h.count(a15) != 1:
    print('ERROR: A015 anchor count=%d' % h.count(a15)); sys.exit(1)
h = h.replace(a15,
    '\tbl\tinit_kernel_el\t\t\t// w0=cpu_boot_mode\n' +
    phys_mark('A015', 0xa015, 0x9f00011c) +
    '\tmov\tx20, x0\n', 1)

# A016: __cpu_setup 返回
a16 = '\tbl\t__cpu_setup\t\t\t// initialise processor\n\tb\t__primary_switch\nSYM_CODE_END(primary_entry)'
if h.count(a16) != 1:
    print('ERROR: A016 anchor count=%d' % h.count(a16)); sys.exit(1)
h = h.replace(a16,
    '\tbl\t__cpu_setup\t\t\t// initialise processor\n' +
    phys_mark('A016', 0xa016, 0x9f000120) +
    '\tb\t__primary_switch\nSYM_CODE_END(primary_entry)', 1)

# A017: __primary_switch 入口
a17 = 'SYM_FUNC_START_LOCAL(__primary_switch)\n'
h = insert_after_once(h, a17,
    phys_mark('A017', 0xa017, 0x9f000124), 'A017 primary_switch')

# A018: __enable_mmu 之前
a18 = '\tadrp\tx2, __pi_init_idmap_pg_dir\n\tbl\t__enable_mmu\n'
h = insert_before_once(h, a18,
    phys_mark('A018', 0xa018, 0x9f000128), 'A018 before enable_mmu')

# __enable_mmu 内部三段
a20 = 'SYM_FUNC_START(__enable_mmu)\n'
h = insert_after_once(h, a20,
    phys_mark('A020', 0xa020, 0x9f000148), 'A020 enable_mmu entry')
a21 = '\tphys_to_ttbr x2, x2\n'
h = insert_before_once(h, a21,
    phys_mark('A021', 0xa021, 0x9f00014c), 'A021 granule ok')
a22 = '\tset_sctlr_el1\tx0\n'
h = insert_before_once(h, a22,
    phys_mark('A022', 0xa022, 0x9f000150), 'A022 before set_sctlr_el1')

open(hp, 'w').write(h)
print('head.S: injected WB64_WDT (disable APSS WDT) + A010-A018 + A020-A022 + MARK0')

# ---- main.c ----
if 'et_probe' in m:
    print('main.c: probe already present, skip')
    sys.exit(0)

probe = '''/* ---- early probe (injected by earlyprobe64_v9.py) ---- */
#include <asm/memory.h>
static void __init et_probe(unsigned int v, unsigned long a)
{
\t*(volatile unsigned int *)__va(a) = v;
}
'''
lines = m.split('\n')

idx = None
for i, l in enumerate(lines):
    if 'void start_kernel(void)' in l and ';' not in l:
        idx = i
        break
if idx is None:
    print('ERROR: start_kernel definition not found'); sys.exit(1)
j = idx
while j > 0:
    prev = lines[j - 1].strip()
    if (prev.startswith('__') or 'asmlinkage' in prev or prev.endswith('\\')):
        j -= 1
    else:
        break
lines = lines[:j] + probe.split('\n') + lines[j:]

def inject_after(tag, imm, addr, anchor, label):
    global lines
    n = sum(1 for l in lines if l.strip() == anchor)
    if n != 1:
        print('ERROR: %s anchor count=%d (need 1): %r' % (label, n, anchor)); sys.exit(1)
    for i, l in enumerate(lines):
        if l.strip() == anchor:
            ind = l[:len(l) - len(l.lstrip())]
            lines = lines[:i+1] + [ind + 'et_probe(0x%04x, 0x%08xUL);' % (imm, addr)] + lines[i+1:]
            return

inject_after('A002', 0xa002, 0x9f000104, 'setup_arch(&command_line);', 'A002 setup_arch')
inject_after('A030', 0xa030, 0x9f000160, 'parse_early_param();', 'A030 parse_early_param')
inject_after('A031', 0xa031, 0x9f000164, 'mm_core_init();', 'A031 mm_core_init')
inject_after('A032', 0xa032, 0x9f000168, 'sched_init();', 'A032 sched_init')
inject_after('A033', 0xa033, 0x9f00016c, 'init_IRQ();', 'A033 init_IRQ')
inject_after('A034', 0xa034, 0x9f000170, 'time_init();', 'A034 time_init')
inject_after('A035', 0xa035, 0x9f000174, 'console_init();', 'A035 console_init')
n = sum(1 for l in lines if l.strip() == 'local_irq_enable();')
if n != 2:
    print('ERROR: local_irq_enable count=%d expect 2' % n); sys.exit(1)
for i, l in enumerate(lines):
    if l.strip() == 'local_irq_enable();':
        ind = l[:len(l) - len(l.lstrip())]
        lines = lines[:i+1] + [ind + 'et_probe(0xa036, 0x9f000178UL);'] + lines[i+1:]
        break
inject_after('A037', 0xa037, 0x9f00017c, 'rest_init();', 'A037 before rest_init')
inject_after('A038', 0xa038, 0x9f000180, 'do_pre_smp_initcalls();', 'A038 pre_smp_initcalls')
inject_after('A039', 0xa039, 0x9f000184, 'smp_init();', 'A039 smp_init')
inject_after('A03a', 0xa03a, 0x9f000188, 'do_basic_setup();', 'A03a basic_setup done')
inject_after('A03b', 0xa03b, 0x9f00018c, 'wait_for_initramfs();', 'A03b wait_for_initramfs')
inject_after('A03c', 0xa03c, 0x9f000190, 'do_initcall_level(level, command_line);', 'A03c initcall level')

# v6 + v9 时间戳
probe2 = '''static u64 wb64_t0;
static inline u64 wb64_now(void)
{
\tu64 v;
\tasm volatile("isb; mrs %0, cntpct_el0" : "=r"(v));
\treturn v;
}
static unsigned int wb64_ic_seq;
static void __init wb64_ic_probe(initcall_t fn)
{
\tu64 now = wb64_now();
\tu64 dt;
\twb64_ic_seq++;
\tif (wb64_ic_seq == 1) {
\t\twb64_t0 = now;
\t\t*(volatile unsigned int *)__va(0x9f000230UL) = (unsigned int)now;
\t\t*(volatile unsigned int *)__va(0x9f000234UL) = (unsigned int)(now >> 32);
\t}
\tdt = now - wb64_t0;
\t*(volatile unsigned int *)__va(0x9f000238UL) = (unsigned int)dt;
\t*(volatile unsigned int *)__va(0x9f00023cUL) = (unsigned int)(dt >> 32);
\t*(volatile unsigned int *)__va(0x9f0001a0UL) = (unsigned int)(unsigned long)fn;
\t*(volatile unsigned int *)__va(0x9f0001a4UL) = (unsigned int)(((unsigned long)fn) >> 32);
\t*(volatile unsigned int *)__va(0x9f0001a8UL) = wb64_ic_seq;
\t/* v14: 把每条 initcall 也写进 klog 环形区（%pS 直接出符号名），
\t * 复位前最后一条就是凶手；470 条会绕圈覆盖早期的，只看尾部。
\t * 放在 fn() 调用之前记录，所以"最后一条 IC 记录"= 进入但没返回的那条。*/
\tpr_info("WBIC %u %pS dt=%ums\\n", wb64_ic_seq, (void *)fn,
\t\t(unsigned int)(dt / 19200));
}
'''
found_et = False
for i,l in enumerate(lines):
    if l.strip()=='*(volatile unsigned int *)__va(a) = v;':
        lines = lines[:i+2] + probe2.split('\n') + lines[i+2:]
        found_et = True
        break
if not found_et:
    print('ERROR: et_probe func not found'); sys.exit(1)
n = sum(1 for l in lines if l.strip()=='ret = fn();')
if n != 1:
    print('ERROR: ret=fn count=%d'%n); sys.exit(1)
for i,l in enumerate(lines):
    if l.strip()=='ret = fn();':
        ind=l[:len(l)-len(l.lstrip())]
        lines = lines[:i] + [ind+'wb64_ic_probe(fn);'] + lines[i:]
        break

open(mp, 'w').write('\n'.join(lines))
print('main.c: injected A002 + A030-A03c (14 C probes) + wb64_ic_probe(fn/seq + CNTPCT timestamps)')

# ---- v7/v8 panic.c hook ----
pp = root + '/kernel/panic.c'
pv = open(pp).read()
if 'WB64_PANIC' in pv:
    print('panic.c: already patched, skip')
else:
    anchor = '\tlen = vscnprintf(buf, sizeof(buf), fmt, args);\n'
    n = pv.count(anchor)
    if n != 1:
        print('ERROR: vpanic anchor count=%d'%n); sys.exit(1)
    inj = '''/* WB64_PANIC: dump panic text to DDR 0x9f000200 */
\t{
\t\tvolatile unsigned int *dst = (volatile unsigned int *)__va(0x9f000200UL);
\t\tconst unsigned char *src = (const unsigned char *)buf;
\t\tint k;
\t\t*dst++ = 0x50574b42;\t/* 'BKWB' marker */
\t\tfor (k = 0; k < 56; k++) {
\t\t\tunsigned int w = 0;
\t\t\tint b;
\t\t\tfor (b = 0; b < 4; b++)
\t\t\t\tw |= ((unsigned int)src[k * 4 + b]) << (b * 8);
\t\t\t*dst++ = w;
\t\t}
\t}
'''
    if '#include <asm/memory.h>' not in pv:
        pv = pv.replace('#include <asm/sections.h>', '#include <asm/sections.h>\n#include <asm/memory.h>', 1)
    pv = pv.replace(anchor, anchor + inj, 1)
    vp_entry = '\tbool _crash_kexec_post_notifiers = crash_kexec_post_notifiers;\n'
    if pv.count(vp_entry) != 1:
        print('ERROR: vpanic decl anchor count=%d'%pv.count(vp_entry)); sys.exit(1)
    pv = pv.replace(vp_entry, vp_entry +
        '\n\t*(volatile unsigned int *)__va(0x9f0001b0UL) = 0x50414e50;\t/* PANP */\n'
        '\t{\n'
        '\t\tunsigned long long wb64_pts;\n'
        '\t\tstatic unsigned int wb64_pcnt;\n'
        '\t\tasm volatile("isb; mrs %0, cntpct_el0" : "=r"(wb64_pts));\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001e4UL) = (unsigned int)(wb64_pts & 0xffff);\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001e8UL) = (unsigned int)((wb64_pts >> 16) & 0xffff);\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001ecUL) = ++wb64_pcnt;\n'
        '\t}\n', 1)
    open(pp, 'w').write(pv)
    print('panic.c: WB64_PANIC text -> 0x9f000200, PANP marker -> 0x9f0001b0, PANIC ts -> 0x1e4/1e8/1ec')

# ---- v8 die() hook ----
tp = root + '/arch/arm64/kernel/traps.c'
tv = open(tp).read()
if 'WB64_DIE' in tv:
    print('traps.c: already patched, skip')
else:
    die_anchor = '\tint ret;\n\tunsigned long flags;\n\n\traw_spin_lock_irqsave(&die_lock, flags);\n'
    if tv.count(die_anchor) != 1:
        print('ERROR: die() anchor count=%d'%tv.count(die_anchor)); sys.exit(1)
    die_inj = (
        '\tint ret;\n\tunsigned long flags;\n\n'
        '\t/* WB64_DIE v10: oops 现场按 16 位切片写，抗 DDR 高16位污染 */\n'
        '\t{\n'
        '\t\tunsigned long wb64_far;\n'
        '\t\tunsigned long long wb64_ts;\n'
        '\t\tasm volatile("mrs %0, far_el1" : "=r"(wb64_far));\n'
        '\t\tasm volatile("isb; mrs %0, cntpct_el0" : "=r"(wb64_ts));\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001b4UL) = 0x44494521;\n'
        '\t\tif (regs) {\n'
        '\t\t\t*(volatile unsigned int *)__va(0x9f0001b8UL) = (unsigned int)((unsigned long)regs->pc & 0xffff);\n'
        '\t\t\t*(volatile unsigned int *)__va(0x9f0001bcUL) = (unsigned int)(((unsigned long)regs->pc >> 16) & 0xffff);\n'
        '\t\t\t*(volatile unsigned int *)__va(0x9f0001d0UL) = (unsigned int)(regs->regs[30] & 0xffff);\n'
        '\t\t\t*(volatile unsigned int *)__va(0x9f0001d4UL) = (unsigned int)((regs->regs[30] >> 16) & 0xffff);\n'
        '\t\t\t*(volatile unsigned int *)__va(0x9f0001d8UL) = (unsigned int)(regs->pstate & 0xffff);\n'
        '\t\t}\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001c0UL) = (unsigned int)err;\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001c4UL) = (unsigned int)(wb64_far & 0xffff);\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001c8UL) = (unsigned int)((wb64_far >> 16) & 0xffff);\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001dcUL) = (unsigned int)(wb64_ts & 0xffff);\n'
        '\t\t*(volatile unsigned int *)__va(0x9f0001e0UL) = (unsigned int)((wb64_ts >> 16) & 0xffff);\n'
        '\t}\n\n'
        '\traw_spin_lock_irqsave(&die_lock, flags);\n'
    )
    tv = tv.replace(die_anchor, die_inj, 1)
    if '#include <asm/memory.h>' not in tv:
        if '#include <asm/atomic.h>' in tv:
            tv = tv.replace('#include <asm/atomic.h>', '#include <asm/memory.h>\n#include <asm/atomic.h>', 1)
        else:
            print('ERROR: no include anchor in traps.c'); sys.exit(1)
    if '#include <asm/memory.h>' not in tv:
        print('ERROR: cannot add memory.h to traps.c'); sys.exit(1)
    open(tp, 'w').write(tv)
    print('traps.c: WB64_DIE -> 0x9f0001b4 (die entry, pc/pstate/err)')

# ---- v11: fault.c do_mem_abort() hook —— 所有 data abort 的唯一统一分发点 ----
# 注意：ESR=0x96000010 (DFSC=0x10 synchronous external abort) 走 do_sea()，
#       不经过 do_bad_area()。do_mem_abort() 才是查表前的总入口，覆盖所有类型。
fp = root + '/arch/arm64/mm/fault.c'
fv = open(fp).read()
if 'WB64_ABORT' in fv:
    print('fault.c: already patched, skip')
else:
    fa = ('void do_mem_abort(unsigned long far, unsigned long esr, struct pt_regs *regs)\n'
          '{\n'
          '\tconst struct fault_info *inf = esr_to_fault_info(esr);\n'
          '\tunsigned long addr = untagged_addr(far);\n')
    if fv.count(fa) != 1:
        print('ERROR: do_mem_abort anchor count=%d' % fv.count(fa)); sys.exit(1)
    inj = ('void do_mem_abort(unsigned long far, unsigned long esr, struct pt_regs *regs)\n'
           '{\n'
           '\tconst struct fault_info *inf = esr_to_fault_info(esr);\n'
           '\tunsigned long addr = untagged_addr(far);\n'
           '\t/* WB64_ABORT v11: 内核态 data abort 现场，按16位切片写，抗高16位污染 */\n'
           '\t{\n'
           '\t\tstatic unsigned int wb64_abort_seq;\n'
           '\t\tstatic int wb64_fault_cnt;\n'
           '\t\tunsigned int wb64_bootseq = *(volatile unsigned int *)__va(0x9f000300UL);\n'
           '\t\twb64_abort_seq++;\n'
           '\t\t*(volatile unsigned int *)__va(0x9f000304UL) = wb64_abort_seq;\n'
           '\t\t*(volatile unsigned int *)__va(0x9f000308UL) = (unsigned int)(far & 0xffff);\n'
           '\t\t*(volatile unsigned int *)__va(0x9f00030cUL) = (unsigned int)((far >> 16) & 0xffff);\n'
           '\t\t*(volatile unsigned int *)__va(0x9f000310UL) = (unsigned int)(esr & 0xffff);\n'
           '\t\t*(volatile unsigned int *)__va(0x9f000314UL) = (unsigned int)((esr >> 16) & 0xffff);\n'
           '\t\tif (regs) {\n'
           '\t\t\t*(volatile unsigned int *)__va(0x9f000318UL) = (unsigned int)((unsigned long)regs->pc & 0xffff);\n'
           '\t\t\t*(volatile unsigned int *)__va(0x9f00031cUL) = (unsigned int)(((unsigned long)regs->pc >> 16) & 0xffff);\n'
           '\t\t}\n'
           '\t\t*(volatile unsigned int *)__va(0x9f000324UL) = wb64_bootseq;\n'
           '\t\t*(volatile unsigned int *)__va(0x9f000320UL) = 0x42414254;\t/* TBAB */\n'
           '\t\t/* WB64 v18: 完整 64 位 PC/FAR/ESR，各 4 个 16 位切片（抗高16位污染） */\n'
           '\t\tif (regs) {\n'
           '\t\t\tunsigned long wb64_pc = (unsigned long)regs->pc;\n'
           '\t\t\tint wb64_i;\n'
           '\t\t\tfor (wb64_i = 0; wb64_i < 4; wb64_i++) {\n'
           '\t\t\t\t*(volatile unsigned int *)__va(0x9f0005a0UL + wb64_i*4) =\n'
           '\t\t\t\t\t(unsigned int)((wb64_pc >> (wb64_i*16)) & 0xffff);\n'
           '\t\t\t\t*(volatile unsigned int *)__va(0x9f0005b0UL + wb64_i*4) =\n'
           '\t\t\t\t\t(unsigned int)((far >> (wb64_i*16)) & 0xffff);\n'
           '\t\t\t}\n'
           '\t\t\tfor (wb64_i = 0; wb64_i < 2; wb64_i++)\n'
           '\t\t\t\t*(volatile unsigned int *)__va(0x9f0005c0UL + wb64_i*4) =\n'
           '\t\t\t\t\t(unsigned int)((esr >> (wb64_i*16)) & 0xffff);\n'
           '\t\t}\n'
           '\t\t/* v18: 符号化写进 klog 环形区，绕开地址位污染；v50: 用户态缺页限流 */\n'
           '\t\tif (slab_is_available() && regs &&\n'
           '\t\t    (!user_mode(regs) || wb64_fault_cnt++ < 24)) {\n'
           '\t\t\tpr_alert("WB64_FAULT pc=%pS far=%pS esr=0x%lx\\n",\n'
           '\t\t\t\t (void *)regs->pc, (void *)far, esr);\n'
           '\t\t\tpr_alert("WB64_ABORT_STACK:");\n'
           '\t\t\tdump_stack();\n'
           '\t\t}\n'
           '\t}\n')
    fv = fv.replace(fa, inj, 1)
    if '#include <asm/memory.h>' not in fv:
        # fault.c include 块里找一个稳定锚点
        inc = '#include <asm/traps.h>\n'
        if fv.count(inc) != 1:
            print('ERROR: fault.c include anchor count=%d' % fv.count(inc)); sys.exit(1)
        fv = fv.replace(inc, inc + '#include <asm/memory.h>\n#include <linux/slab.h>\n', 1)
    elif '#include <linux/slab.h>' not in fv:
        fv = fv.replace('#include <asm/traps.h>\n', '#include <asm/traps.h>\n#include <linux/slab.h>\n', 1)
    open(fp, 'w').write(fv)
    print('fault.c: WB64_ABORT hook -> do_mem_abort (all data aborts incl external), FAR/ESR/PC slices -> 0x300-0x324')

# ---- v12: printk -> DDR 环形日志缓冲 ----
# 把每条 printk 展开后写进 DDR，复位后回 LK 一次读全，直接看内核在 0.75s 里做了什么。
# 环形区 0x9f000600 起，256 槽 * 0x80B = 32KB，到 0x9f008600（远离 PON 0x400 / abort 0x300）。
# 每槽：word0=seq(低16)，word1..word31 = 62 字符，每 word 低16位放2字符(抗高16位污染)。
# 防递归：static busy 标志；只在 MMU on 且 kimage_voffset 就绪后写。
kp = root + '/kernel/printk/printk.c'
kv = open(kp).read()
if 'WB64_KLOG' in kv:
    print('printk.c: WB64_KLOG already patched, skip')
else:
    ka = ('asmlinkage int vprintk_emit(int facility, int level,\n'
          '\t\t\t    const struct dev_printk_info *dev_info,\n'
          '\t\t\t    const char *fmt, va_list args)\n'
          '{\n')
    if kv.count(ka) != 1:
        print('ERROR: vprintk_emit anchor count=%d' % kv.count(ka)); sys.exit(1)
    kinj = ('asmlinkage int vprintk_emit(int facility, int level,\n'
            '\t\t\t    const struct dev_printk_info *dev_info,\n'
            '\t\t\t    const char *fmt, va_list args)\n'
            '{\n'
            '\t/* WB64_KLOG v13: mirror printk to DDR ring @0x9f000600 (256*0x80=32KB) */\n'
            '\t/* v13: 必须等线性映射建立(setup_arch/paging_init 之后)才能 __va() 写 DDR，\n'
            '\t * 否则第一个 pr_notice(linux_banner) 就会 translation fault 递归挂死。\n'
            '\t * slab_is_available() 在 mm_core_init() 之后为真，线性映射必已就绪。*/\n'
            '\t{\n'
            '\t\tstatic unsigned int wb64_klog_seq;\n'
            '\t\tstatic int wb64_klog_busy;\n'
            '\t\tchar wb64_kbuf[63];\n'
            '\t\tva_list wb64_kap;\n'
            '\t\tint wb64_kn, wb64_ki;\n'
            '\t\tvolatile unsigned int *wb64_kdst;\n'
            '\t\tif (!wb64_klog_busy && kimage_voffset && slab_is_available()) {\n'
            '\t\t\twb64_klog_busy = 1;\n'
            '\t\t\t/* 首次放行: 0x510=KARM 0x514=放行后计数，证明 hook 真的 armed 过 */\n'
            '\t\t\t*(volatile unsigned int *)__va(0x9f000510UL) = 0x4d52414bUL;\n'
            '\t\t\t*(volatile unsigned int *)__va(0x9f000514UL) = wb64_klog_seq;\n'
            '\t\t\tva_copy(wb64_kap, args);\n'
            '\t\t\twb64_kn = vsnprintf(wb64_kbuf, sizeof(wb64_kbuf), fmt, wb64_kap);\n'
            '\t\t\tva_end(wb64_kap);\n'
            '\t\t\tif (wb64_kn > 62) wb64_kn = 62;\n'
            '\t\t\tif (wb64_kn < 0) wb64_kn = 0;\n'
            '\t\t\twb64_kdst = (volatile unsigned int *)__va(\n'
            '\t\t\t\t0x9f000600UL + (wb64_klog_seq & 255) * 0x80UL);\n'
            '\t\t\twb64_kdst[0] = 0x4b4c4f47UL | (wb64_klog_seq & 0xffff);\n'
            '\t\t\tfor (wb64_ki = 0; wb64_ki < 31; wb64_ki++) {\n'
            '\t\t\t\tunsigned int wb64_w = 0;\n'
            '\t\t\t\tint wb64_p = wb64_ki * 2;\n'
            '\t\t\t\tif (wb64_p < wb64_kn)\n'
            '\t\t\t\t\twb64_w |= (unsigned int)(unsigned char)wb64_kbuf[wb64_p];\n'
            '\t\t\t\tif (wb64_p + 1 < wb64_kn)\n'
            '\t\t\t\t\twb64_w |= ((unsigned int)(unsigned char)wb64_kbuf[wb64_p + 1]) << 8;\n'
            '\t\t\t\twb64_kdst[wb64_ki + 1] = wb64_w;\n'
            '\t\t\t}\n'
            '\t\t\twb64_klog_seq++;\n'
            '\t\t\twb64_klog_busy = 0;\n'
            '\t\t}\n'
            '\t}\n')
    kv = kv.replace(ka, kinj, 1)
    if '#include <linux/kernel.h>' not in kv:
        print('ERROR: printk.c kernel.h include missing'); sys.exit(1)
    # kimage_voffset / __va 声明在 asm/memory.h，printk.c 经 linux/mm.h 间接包含；
    # 为稳妥显式加一次（多数内核已有，重复无害）
    if '#include <asm/memory.h>' not in kv:
        kv = kv.replace('#include <linux/kernel.h>',
                        '#include <linux/kernel.h>\n#include <asm/memory.h>', 1)
    if '#include <linux/slab.h>' not in kv:
        # v13: slab_is_available() 声明在 linux/slab.h
        kv = kv.replace('#include <linux/mm.h>',
                        '#include <linux/mm.h>\n#include <linux/slab.h>', 1)
    open(kp, 'w').write(kv)
    print('printk.c: WB64_KLOG -> vprintk_emit, DDR ring 0x9f000600 (256*0x80=32KB, 62 chars/slot)')

# ---- v13: 复位路径探针（判定"内核主动 restart" vs 外部硬复位）----
# 槽位：0x520/0x524/0x528 kernel_restart + LR，0x52c orderly_reboot，
#       0x530 emergency_restart，0x534 kernel_power_off，
#       0x540/0x544/0x548 do_msm_poweroff + LR。
def wb64_inject_mark(path, anchor, magic, mark_addr, lr_addr, inc, tag):
    src = open(path).read()
    if tag in src:
        print('%s: %s already present, skip' % (path.split('/')[-1], tag))
        return
    if src.count(anchor) != 1:
        print('ERROR: %s anchor count=%d (need 1) for %s: %r'
              % (path.split('/')[-1], src.count(anchor), tag, anchor[:60]))
        sys.exit(1)
    inc = '\n'.join('#include <%s>' % h for h in inc)
    body = ('/* %s v13: 复位路径探针 */\n'
            '\t*(volatile unsigned int *)__va(0x%xUL) = 0x%08xUL;\n' % (tag, mark_addr, magic))
    if lr_addr:
        body += ('\t{\n'
                 '\t\tunsigned long wb64_rlr = (unsigned long)__builtin_return_address(0);\n'
                 '\t\t*(volatile unsigned int *)__va(0x%xUL) = (unsigned int)(wb64_rlr & 0xffffUL);\n'
                 '\t\t*(volatile unsigned int *)__va(0x%xUL) = (unsigned int)((wb64_rlr >> 16) & 0xffffUL);\n'
                 '\t}\n' % (lr_addr, lr_addr + 4))
    src = src.replace(anchor, anchor + body, 1)
    if '#include <asm/memory.h>' not in src:
        # 插到第一个 linux/ 头文件之前，保证 __va 可用
        i = src.find('#include <linux/')
        if i < 0:
            print('ERROR: %s no linux/ include' % path); sys.exit(1)
        src = src[:i] + '#include <asm/memory.h>\n' + src[i:]
    open(path, 'w').write(src)
    print('%s: %s -> 0x%x%s' % (path.split('/')[-1], tag, mark_addr,
                               (' LR->0x%x' % lr_addr) if lr_addr else ''))

wb64_inject_mark(root + '/kernel/reboot.c',
                 'void kernel_restart(char *cmd)\n{\n',
                 0x5453524b, 0x9f000520, 0x9f000524, [], 'WB64_KRST')
wb64_inject_mark(root + '/kernel/reboot.c',
                 'void orderly_reboot(void)\n{\n',
                 0x42524f4b, 0x9f00052c, None, [], 'WB64_KORB')
wb64_inject_mark(root + '/kernel/reboot.c',
                 'void emergency_restart(void)\n{\n',
                 0x474d454b, 0x9f000530, None, [], 'WB64_KEMG')
wb64_inject_mark(root + '/kernel/reboot.c',
                 'void kernel_power_off(void)\n{\n',
                 0x4657504b, 0x9f000534, None, [], 'WB64_KPWF')
wb64_inject_mark(root + '/drivers/power/reset/msm-poweroff.c',
                 'static int do_msm_poweroff(struct sys_off_data *data)\n{\n',
                 0x504d5350, 0x9f000540, 0x9f000544, [], 'WB64_PSMP')

# ---- v13: 新鲜度时间戳（证明"本轮"内核确实跑到这些点）----
# CNTPCT 每轮都不同，DDR 里只要看到和上次不同的值 => 本轮写入。
mm2 = open(mp).read()
if '0x9f0001f0UL' not in mm2:
    def ts_after(src, anchor_line, addr, label):
        if src.count(anchor_line) != 1:
            print('ERROR: ts anchor %s count=%d' % (label, src.count(anchor_line)))
            sys.exit(1)
        ins = ('\t{ u64 wb64_ts; asm volatile("isb; mrs %0, cntpct_el0" : "=r"(wb64_ts)); '
               '*(volatile unsigned int *)__va(0x' + ('%x' % addr) +
               'UL) = (unsigned int)(wb64_ts & 0xffff); }')
        return src.replace(anchor_line, anchor_line + '\n' + ins, 1)
    mm2 = ts_after(mm2, '\tet_probe(0xa002, 0x9f000104UL);', 0x9f0001f0, 'after setup_arch')
    mm2 = ts_after(mm2, '\tet_probe(0xa031, 0x9f000164UL);', 0x9f0001f4, 'after mm_core_init')
    open(mp, 'w').write(mm2)
    print('main.c: CNTPCT freshness -> 0x1f0 (after setup_arch) / 0x1f4 (after mm_core_init)')
else:
    print('main.c: freshness timestamps already present, skip')

# ---- v15: msm_serial probe 分步进度标记 ----
def wb64_serial_marks(path):
    src = open(path).read()
    if 'WB64_MARK' in src:
        print('msm_serial.c: WB64_MARK already present, skip')
        return
    macro = ('\n/* WB64 v15: 串口 probe 分步进度标记 */\n'
             '#define WB64_MARK(n) do { \\\n'
             '\tif (slab_is_available()) { \\\n'
             '\tunsigned long wb64_ts; \\\n'
             '\tvolatile unsigned int *wb64_hist = (volatile unsigned int *)__va(0x9f008800UL); \\\n'
             '\tunsigned int wb64_hi = wb64_hist[0] & 63U; \\\n'
             '\tasm volatile("isb; mrs %0, cntpct_el0" : "=r"(wb64_ts)); \\\n'
             '\twb64_hist[1 + wb64_hi * 2] = 0x4d4b0000UL | (unsigned int)(n); \\\n'
             '\twb64_hist[2 + wb64_hi * 2] = (unsigned int)(wb64_ts & 0xffffUL); \\\n'
             '\twb64_hist[0] = wb64_hi + 1; \\\n'
             '\t*(volatile unsigned int *)__va(0x9f000560UL) = 0x4d4b0000UL | (unsigned int)(n); \\\n'
             '\t*(volatile unsigned int *)__va(0x9f000564UL) = (unsigned int)(wb64_ts & 0xffffUL); \\\n'
             '\t} \\\n'
             '} while (0)\n')
    if '#include <asm/memory.h>' not in src:
        src = src.replace('#include <linux/', '#include <asm/memory.h>\n#include <linux/', 1)
    if '#include <linux/slab.h>' not in src:
        src = src.replace('#include <linux/', '#include <linux/slab.h>\n#include <linux/', 1)
    # 宏放到最后一个 #include 之后
    idx = src.find('#include ')
    if idx < 0:
        print('ERROR: msm_serial.c no include'); sys.exit(1)
    eol = src.find('\n', idx) + 1
    src = src[:eol] + macro + src[eol:]

    pats = [
        # a1: uartclk 打印之后
        ('\tport->uartclk = clk_get_rate(msm_port->clk);\n'
         '\tdev_info(&pdev->dev, "uartclk = %d\\n", port->uartclk);\n',
         '\tport->uartclk = clk_get_rate(msm_port->clk);\n'
         '\tdev_info(&pdev->dev, "uartclk = %d\\n", port->uartclk);\n'
         '\tWB64_MARK(0x11);\n'),
        # a2: 进 uart_add_one_port 前 + 返回后
        ('\tplatform_set_drvdata(pdev, port);\n'
         '\n'
         '\treturn uart_add_one_port(&msm_uart_driver, port);\n',
         '\tWB64_MARK(0x12);\n'
         '\tplatform_set_drvdata(pdev, port);\n'
         '\n'
         '\t{ int wb64_ret = uart_add_one_port(&msm_uart_driver, port);\n'
         '\t  WB64_MARK(0x13);\n'
         '\t  return wb64_ret; }\n'),
        # a3: msm_init_clock 内部逐步
        ('\tdev_pm_opp_set_rate(port->dev, port->uartclk);\n'
         '\tclk_prepare_enable(msm_port->clk);\n'
         '\tclk_prepare_enable(msm_port->pclk);\n'
         '\tmsm_serial_set_mnd_regs(port);\n',
         '\tWB64_MARK(0x21);\n'
         '\tdev_pm_opp_set_rate(port->dev, port->uartclk);\n'
         '\tWB64_MARK(0x22);\n'
         '\tclk_prepare_enable(msm_port->clk);\n'
         '\tWB64_MARK(0x23);\n'
         '\tclk_prepare_enable(msm_port->pclk);\n'
         '\tWB64_MARK(0x24);\n'
         '\tmsm_serial_set_mnd_regs(port);\n'
         '\tWB64_MARK(0x25);\n'),
        # a4: msm_startup 入口 / init_clock 返回
        ('\tmsm_init_clock(port);\n'
         '\n'
         '\tif (likely(port->fifosize > 12))\n',
         '\tWB64_MARK(0x31);\n'
         '\tmsm_init_clock(port);\n'
         '\tWB64_MARK(0x32);\n'
         '\n'
         '\tif (likely(port->fifosize > 12))\n'),
        # a5: dma 申请前后
        ('\t\tmsm_request_tx_dma(msm_port, msm_port->uart.mapbase);\n'
         '\t\tmsm_request_rx_dma(msm_port, msm_port->uart.mapbase);\n',
         '\t\tmsm_request_tx_dma(msm_port, msm_port->uart.mapbase);\n'
         '\t\tWB64_MARK(0x33);\n'
         '\t\tmsm_request_rx_dma(msm_port, msm_port->uart.mapbase);\n'
         '\t\tWB64_MARK(0x34);\n'),
        # a6: request_irq 前后
        ('\tret = request_irq(port->irq, msm_uart_irq, IRQF_TRIGGER_HIGH,\n'
         '\t\t\t  msm_port->name, port);\n',
         '\tWB64_MARK(0x35);\n'
         '\tret = request_irq(port->irq, msm_uart_irq, IRQF_TRIGGER_HIGH,\n'
         '\t\t\t  msm_port->name, port);\n'
         '\tWB64_MARK(0x36);\n'),
    ]
    for a, b in pats:
        if src.count(a) != 1:
            print('ERROR: msm_serial.c anchor count=%d for %r'
                  % (src.count(a), a[:50]))
            sys.exit(1)
        src = src.replace(a, b, 1)
    open(path, 'w').write(src)
    print('msm_serial.c: WB64_MARK steps 0x11-0x36 -> 0x9f000560/0x9f000564')

wb64_serial_marks(root + '/drivers/tty/serial/msm_serial.c')

# ---- v16: uart_configure_port / clk_enable / SError 细粒度打点 ----
def wb64_insert_macro(src):
    macro = ('\n/* WB64 v16: 分步打点（有 slab 守卫，早期不会碰未建立线性映射）*/\n'
             '#define WB64_MARK(n) do { \\\n'
             '\tif (slab_is_available()) { \\\n'
             '\tunsigned long wb64_ts; \\\n'
             '\tvolatile unsigned int *wb64_hist = (volatile unsigned int *)__va(0x9f008800UL); \\\n'
             '\tunsigned int wb64_hi = wb64_hist[0] & 63U; \\\n'
             '\tasm volatile("isb; mrs %0, cntpct_el0" : "=r"(wb64_ts)); \\\n'
             '\twb64_hist[1 + wb64_hi * 2] = 0x4d4b0000UL | (unsigned int)(n); \\\n'
             '\twb64_hist[2 + wb64_hi * 2] = (unsigned int)(wb64_ts & 0xffffUL); \\\n'
             '\twb64_hist[0] = wb64_hi + 1; \\\n'
             '\t*(volatile unsigned int *)__va(0x9f000560UL) = 0x4d4b0000UL | (unsigned int)(n); \\\n'
             '\t*(volatile unsigned int *)__va(0x9f000564UL) = (unsigned int)(wb64_ts & 0xffffUL); \\\n'
             '\t} \\\n'
             '} while (0)\n')
    if '#include <asm/memory.h>' not in src:
        src = src.replace('#include <linux/', '#include <asm/memory.h>\n#include <linux/', 1)
    if '#include <linux/slab.h>' not in src:
        src = src.replace('#include <linux/', '#include <linux/slab.h>\n#include <linux/', 1)
    i = src.find('#include ')
    assert i >= 0
    e = src.find('\n', i) + 1
    return src[:e] + macro + src[e:]


def wb64_patch(path, pairs, add_macro=True):
    src = open(path).read()
    if 'WB64 v16' in src:
        print('%s: v16 already present, skip' % path.split('/')[-1]); return
    if add_macro:
        src = wb64_insert_macro(src)
    for a, b in pairs:
        n = src.count(a)
        if n != 1:
            print('ERROR: %s anchor count=%d for %r'
                  % (path.split('/')[-1], n, a[:70])); sys.exit(1)
        src = src.replace(a, b, 1)
    open(path, 'w').write(src)
    print('%s: v16 marks inserted (%d)' % (path.split('/')[-1], len(pairs)))


# 1) msm_serial.c：msm_power / set_mctrl / console_setup
sc = root + '/drivers/tty/serial/msm_serial.c'
if 'WB64 v16' not in open(sc).read():
    s = open(sc).read()
    pairs = [
        ('static void msm_config_port(struct uart_port *port, int flags)\n'
         '{\n',
         'static void msm_config_port(struct uart_port *port, int flags)\n'
         '{\n'
         '\tWB64_MARK(0x4a);\n'),
        ('\tif (!request_mem_region(port->mapbase, size, "msm_serial"))\n'
         '\t\treturn -EBUSY;\n',
         '\tif (!request_mem_region(port->mapbase, size, "msm_serial"))\n'
         '\t\treturn -EBUSY;\n'
         '\tWB64_MARK(0x4b);\n'),
        ('\tport->membase = ioremap(port->mapbase, size);\n',
         '\tport->membase = ioremap(port->mapbase, size);\n'
         '\tWB64_MARK(0x4c);\n'),
        ('\tcase 0:\n'
         '\t\tdev_pm_opp_set_rate(port->dev, port->uartclk);\n'
         '\t\tclk_prepare_enable(msm_port->clk);\n'
         '\t\tclk_prepare_enable(msm_port->pclk);\n'
         '\t\tbreak;\n',
         '\tcase 0:\n'
         '\t\tWB64_MARK(0x41);\n'
         '\t\t*(volatile unsigned int *)__va(0x9f000594UL) = 0;\n'
         '\t\tdev_pm_opp_set_rate(port->dev, port->uartclk);\n'
         '\t\tWB64_MARK(0x42);\n'
         '\t\tclk_prepare_enable(msm_port->clk);\n'
         '\t\tWB64_MARK(0x43);\n'
         '\t\tclk_prepare_enable(msm_port->pclk);\n'
         '\t\tWB64_MARK(0x44);\n'
         '\t\tbreak;\n'),
        ('static void msm_set_mctrl(struct uart_port *port, unsigned int mctrl)\n'
         '{\n'
         '\tunsigned int mr;\n',
         'static void msm_set_mctrl(struct uart_port *port, unsigned int mctrl)\n'
         '{\n'
         '\tunsigned int mr;\n'
         '\tWB64_MARK(0x45);\n'),
        ('\tmsm_init_clock(port);\n'
         '\n'
         '\tif (options)\n'
         '\t\tuart_parse_options(options, &baud, &parity, &bits, &flow);\n'
         '\n'
         '\tpr_info("msm_serial: console setup on port #%d\\n", port->line);\n',
         '\tWB64_MARK(0x47);\n'
         '\tmsm_init_clock(port);\n'
         '\tWB64_MARK(0x48);\n'
         '\n'
         '\tif (options)\n'
         '\t\tuart_parse_options(options, &baud, &parity, &bits, &flow);\n'
         '\n'
         '\tpr_info("msm_serial: console setup on port #%d\\n", port->line);\n'
         '\tWB64_MARK(0x49);\n'),
    ]
    for a, b in pairs:
        if s.count(a) != 1:
            print('ERROR: msm_serial.c v16 anchor count=%d for %r'
                  % (s.count(a), a[:60])); sys.exit(1)
        s = s.replace(a, b, 1)
    open(sc, 'w').write(s)
    print('msm_serial.c: v16 marks 0x41-0x49 inserted')
else:
    print('msm_serial.c: v16 already present, skip')

# 2) serial_core.c：uart_configure_port 各子步骤
wb64_patch(root + '/drivers/tty/serial/serial_core.c', [
    ('\t\tport->ops->config_port(port, flags);\n',
     '\t\tport->ops->config_port(port, flags);\n\t\tWB64_MARK(0x60);\n'),
    ('\t\tuart_report_port(drv, port);\n',
     '\t\tuart_report_port(drv, port);\n\t\tWB64_MARK(0x61);\n'),
    ('\t\tscoped_guard(uart_port_lock_irqsave, port) {\n'
     '\t\t\tport->mctrl &= TIOCM_DTR;\n',
     '\t\tWB64_MARK(0x6c);\n'
     '\t\tscoped_guard(uart_port_lock_irqsave, port) {\n'
     '\t\t\tport->mctrl &= TIOCM_DTR;\n'),
    ('\t\t/* Power up port for set_mctrl() */\n'
     '\t\tuart_change_pm(state, UART_PM_STATE_ON);\n',
     '\t\tWB64_MARK(0x62);\n'
     '\t\t/* Power up port for set_mctrl() */\n'
     '\t\tuart_change_pm(state, UART_PM_STATE_ON);\n'
     '\t\tWB64_MARK(0x63);\n'),
    ('\t\tif (uart_console(port))\n'
     '\t\t\tconsole_lock();\n'
     '\n'
     '\t\tWB64_MARK(0x62);\n',
     '\t\tWB64_MARK(0x69);\n'
     '\t\tif (uart_console(port))\n'
     '\t\t\tconsole_lock();\n'
     '\t\tWB64_MARK(0x6a);\n'
     '\n'
     '\t\tWB64_MARK(0x62);\n'),
    ('\t\tuart_rs485_config(port);\n',
     '\t\tWB64_MARK(0x64);\n\t\tuart_rs485_config(port);\n'),
    ('\t\tif (port->cons && !console_is_registered(port->cons))\n'
     '\t\t\tregister_console(port->cons);\n',
     '\t\tWB64_MARK(0x65);\n'
     '\t\tif (port->cons && !console_is_registered(port->cons)) {\n'
     '\t\t\tregister_console(port->cons);\n'
     '\t\t\tWB64_MARK(0x66);\n'
     '\t\t}\n'),
    ('\t\tif (port && port->ops->pm)\n'
     '\t\t\tport->ops->pm(port, pm_state, state->pm_state);\n',
     '\t\tWB64_MARK(0x67);\n'
     '\t\tif (port && port->ops->pm)\n'
     '\t\t\tport->ops->pm(port, pm_state, state->pm_state);\n'
     '\t\tWB64_MARK(0x68);\n'),
])

# 3) clk.c：clk_core_enable 入口写时钟名，ops->enable 后再打点
wb64_patch(root + '/drivers/clk/clk.c', [
    ('static int clk_core_enable(struct clk_core *core)\n'
     '{\n'
     '\tint ret = 0;\n',
     'static int clk_core_enable(struct clk_core *core)\n'
     '{\n'
     '\tint ret = 0;\n'
     '\tWB64_MARK(0x70);\n'
     '\t{ const char *wb64_nm = core ? core->name : "(null)";\n'
     '\t  volatile unsigned int *wb64_d =\n'
     '\t\t(volatile unsigned int *)__va(0x9f000568UL);\n'
     '\t  int wb64_i;\n'
     '\t  for (wb64_i = 0; wb64_i < 8; wb64_i++)\n'
     '\t\twb64_d[wb64_i] = (unsigned char)(wb64_nm[wb64_i] ? wb64_nm[wb64_i] : 0);\n'
     '\t}\n'),
    ('\t\tif (core->ops->enable)\n'
     '\t\t\tret = core->ops->enable(core->hw);\n',
     '\t\tif (core->ops->enable)\n'
     '\t\t\tret = core->ops->enable(core->hw);\n'
     '\t\tWB64_MARK(0x71);\n'),
    ('static int clk_core_prepare(struct clk_core *core)\n'
     '{\n'
     '\tint ret = 0;\n',
     'static int clk_core_prepare(struct clk_core *core)\n'
     '{\n'
     '\tint ret = 0;\n'
     '\tWB64_MARK(0x72);\n'),
    ('\t\tif (core->ops->prepare)\n'
     '\t\t\tret = core->ops->prepare(core->hw);\n',
     '\t\tif (core->ops->prepare)\n'
     '\t\t\tret = core->ops->prepare(core->hw);\n'
     '\t\tWB64_MARK(0x73);\n'),
    ('static int clk_core_prepare_enable(struct clk_core *core)\n'
     '{\n'
     '\tint ret;\n',
     'static int clk_core_prepare_enable(struct clk_core *core)\n'
     '{\n'
     '\tint ret;\n'
     '\tWB64_MARK(0x74);\n'),
])

# OPP set_rate
wb64_patch(root + '/drivers/opp/core.c', [
    ('int dev_pm_opp_set_rate(struct device *dev, unsigned long target_freq)\n'
     '{\n',
     'int dev_pm_opp_set_rate(struct device *dev, unsigned long target_freq)\n'
     '{\n'
     '\tWB64_MARK(0x76);\n'),
    ('\t\tif (!_get_opp_count(opp_table)) {\n'
     '\t\t\treturn opp_table->config_clks(dev, opp_table, NULL,\n'
     '\t\t\t\t\t\t      &target_freq, false);\n'
     '\t\t}\n',
     '\t\tif (!_get_opp_count(opp_table)) {\n'
     '\t\t\tWB64_MARK(0x77);\n'
     '\t\t\treturn opp_table->config_clks(dev, opp_table, NULL,\n'
     '\t\t\t\t\t\t      &target_freq, false);\n'
     '\t\t}\n'),
])

# 4) SError 钩子
tp = root + '/arch/arm64/kernel/traps.c'
if 'WB64_SERR' not in open(tp).read():
    s = open(tp).read()
    a = ('void __noreturn arm64_serror_panic(struct pt_regs *regs, unsigned long esr)\n'
         '{\n'
         '\tadd_taint(TAINT_MACHINE_CHECK, LOCKDEP_STILL_OK);\n')
    b = ('void __noreturn arm64_serror_panic(struct pt_regs *regs, unsigned long esr)\n'
         '{\n'
         '\t/* WB64_SERR v16: SError 现场 */\n'
         '\t{ volatile unsigned int *wb64_se =\n'
         '\t\t(volatile unsigned int *)__va(0x9f000580UL);\n'
         '\t  wb64_se[0] = 0x53455252UL;\n'
         '\t  wb64_se[1] = (unsigned int)esr;\n'
         '\t  wb64_se[2] = (unsigned int)(esr >> 32);\n'
         '\t  wb64_se[3] = regs ? (unsigned int)(unsigned long)regs->pc : 0;\n'
         '\t  wb64_se[4] = regs ? (unsigned int)(((unsigned long)regs->pc) >> 32) : 0;\n'
         '\t}\n'
         '\tadd_taint(TAINT_MACHINE_CHECK, LOCKDEP_STILL_OK);\n')
    if s.count(a) != 1:
        print('ERROR: traps.c SError anchor count=%d' % s.count(a)); sys.exit(1)
    s = s.replace(a, b, 1)
    if '#include <asm/memory.h>' not in s:
        s = s.replace('#include <linux/', '#include <asm/memory.h>\n#include <linux/', 1)
    open(tp, 'w').write(s)
    print('traps.c: WB64_SERR -> 0x9f000580')
else:
    print('traps.c: WB64_SERR already present, skip')

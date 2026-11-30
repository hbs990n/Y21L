#!/usr/bin/env python3
"""给 lk2nd 源码打补丁：LK 启动第一时间读 PMIC PON 复位原因写 DDR（WB_PON）。

用法: python3 lk1st_pon_patch.py <lk2nd源码根目录>

背景：
  64 位主线内核在 initcall 阶段约 0.756 秒后被定时 PS_HOLD 硬复位，
  绕开 panic/die/abort 全部内核异常路径。要定位复位源，需读 PMIC PON reason。
  但问题是我们每次靠按键(音量下+电源)把设备弄回 LK，按键本身会写 PS_HOLD/RESIN
  类 reason，污染读数。对照实验已证明 WARM_RESET_REASON1 是唯一差异信号。

方案：
  在 aboot_init() 入口第一句（spmi_init() 已在 target_init() 内完成，
  且早于 check_hard_reboot_mode() 对 0x88F 的 scrub）立即读 PON reason 组，
  写进 DDR 0x9f000400 起的 8 槽环形缓冲。每轮启动递增计数、覆盖当前槽，
  这样即使反复崩溃重启，DDR 里仍保留最近 8 次启动各自的第一手 PON reason，
  回 LK 后 fastboot oem debug readl 逐个读出即可，完全绕开按键污染。

DDR 布局（全部在 0x9f000xxx 保留区，oem debug readl 可读，且不冲突内核探针）：
  0x400 = 启动计数(每次+1)  0x404 = magic 0x504f4e57 ('PONW')
  0x408 + slot*0x20 (slot = count & 7)，每槽 8 个 u32：
    +0x00 magic 0x504f4e31 ('PON1')
    +0x04 PON_REASON1     (0x808)
    +0x08 WARM_RESET_REASON1 (0x80a)  <- 关键：崩溃时 0x02=PS_HOLD
    +0x0c POFF_REASON1    (0x80c)
    +0x0d 不用(对齐) -> 实际用 u32 读，取 0x80c 与 0x80d 合并
    +0x10 INT_RT_STS      (0x810)
    +0x14 PON_REASON2     (0x809)
    +0x18 WARM_RESET_REASON2 (0x80b)
    +0x1c SOFT_RESET_REASON2 (0x80f)

实现要点：
  - 只改 app/aboot/aboot.c，不动 scm.c（HVC 补丁在那，避免锚点冲突）。
  - pm8x41_reg_read 无头文件声明，用一致的 extern 声明。
  - 纯只读 PMIC + 写 DDR，不写任何复位控制寄存器（避免 PS_HOLD 黑屏踩坑）。
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'lk2nd'
fails = []
MARK = 'WB_PON'

def patch(relpath, fn, tag):
    p = os.path.join(root, relpath)
    if not os.path.exists(p):
        fails.append('%s: 文件不存在 %s' % (tag, relpath))
        return
    s = open(p, encoding='utf-8', errors='surrogateescape').read()
    if MARK in s:
        print('%s: 已打过（幂等跳过） %s' % (tag, relpath))
        return
    new = fn(s)
    if new == s:
        fails.append('%s: 未匹配到锚点 %s' % (tag, relpath))
        return
    open(p, 'w', encoding='utf-8', errors='surrogateescape').write(new)
    print('%s: 已应用 %s' % (tag, relpath))

def replace_once(s, old, new, tag):
    if old not in s:
        fails.append('锚点缺失[%s]: %r' % (tag, old[:80]))
        return s
    return s.replace(old, new, 1)

# ------------------------------------------------------------------ aboot.c
def patch_aboot(s):
    # 1) 宏 + extern 声明：插在 aboot_init 定义之前（唯一锚点）
    anchor = 'void aboot_init(const struct app_descriptor *app)\n{\n'
    code = '''/* WB_PON: LK 启动第一时间读 PMIC PON reason 写 DDR，避免按键回 LK 污染 */
extern uint8_t pm8x41_reg_read(uint32_t addr);
#define WB_PON_BASE   0x9f000400u
#define WB_PON_CNT    0x9f000400u
#define WB_PON_MAGIC  0x9f000404u
#define WB_PON_SLOT(n) (0x9f000408u + ((n) & 7) * 0x20u)
static void wb_pon_capture(void)
{
\tvolatile unsigned int *cnt = (volatile unsigned int *)WB_PON_CNT;
\tvolatile unsigned int *slot;
\tunsigned int n;
\t++*cnt;
\tn = *cnt;
\t*(volatile unsigned int *)WB_PON_MAGIC = 0x504f4e57u; /* 'PONW' */
\tslot = (volatile unsigned int *)WB_PON_SLOT(n);
\tslot[0] = 0x504f4e31u; /* 'PON1' 本槽有效标记 */
\tslot[1] = pm8x41_reg_read(0x808); /* PON_REASON1 */
\tslot[2] = pm8x41_reg_read(0x80a); /* WARM_RESET_REASON1: 崩溃=0x02(PS_HOLD) */
\tslot[3] = pm8x41_reg_read(0x80c); /* POFF_REASON1 */
\tslot[4] = pm8x41_reg_read(0x810); /* INT_RT_STS */
\tslot[5] = pm8x41_reg_read(0x809); /* PON_REASON2 */
\tslot[6] = pm8x41_reg_read(0x80b); /* WARM_RESET_REASON2 */
\tslot[7] = pm8x41_reg_read(0x80f); /* SOFT_RESET_REASON2 */
}

''' + anchor
    s = replace_once(s, anchor, code, 'aboot-pon-func')

    # 2) 在 aboot_init 入口第一句调用（在 msm_wdog_init 之前）
    anchor2 = ('void aboot_init(const struct app_descriptor *app)\n{\n'
               '\tunsigned reboot_mode = 0;\n')
    code2 = ('void aboot_init(const struct app_descriptor *app)\n{\n'
             '\twb_pon_capture();\n'
             '\tunsigned reboot_mode = 0;\n')
    s = replace_once(s, anchor2, code2, 'aboot-pon-call')
    return s

patch('app/aboot/aboot.c', patch_aboot, 'PON-aboot')

if fails:
    for f in fails:
        print('ERROR: ' + f)
    sys.exit(1)

print('lk1st_pon_patch: ALL OK')

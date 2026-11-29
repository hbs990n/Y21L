#!/usr/bin/env python3
"""给 lk2nd/lk1st 的 fastboot 增加一组「PC 终端直接控制启动模式」的命令。

幂等，可重复运行。

背景
----
LK（一级引导）阶段的硬件串口是 BLSP1 UART2，本机没有接 UART-TTL 转接线，
所以 LK 的串口控制台看不到。但 LK 阶段 USB 已经跑起 fastboot 协议，
用现有的 USB 数据线就能从 PC 终端直接给 LK 下命令。

本补丁在 lk2nd/fastboot/misc.c 追加：

    fastboot oem reboot                 -> 正常重启进系统
    fastboot oem reboot system          -> 同上
    fastboot oem reboot bootloader      -> 重启回 fastboot / LK
    fastboot oem reboot fastboot        -> 同上
    fastboot oem reboot recovery        -> 重启进 recovery
    fastboot oem reboot edl             -> 重启进 9008 紧急下载模式
    fastboot oem reboot-recovery        -> 独立别名（同 reboot recovery）
    fastboot oem reboot-bootloader      -> 独立别名
    fastboot oem shutdown               -> 关机

原有的 `oem reboot-edl` 保留不变（用 '-' 边界，与 `oem reboot` 不冲突）。
已有标准命令 `reboot` / `reboot-bootloader` / `continue` / `boot` 也不受影响。

用法：python3 lk_fastbootctl_patch.py <lk2nd源码根目录>
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'lk2nd'
rel = 'lk2nd/fastboot/misc.c'
path = os.path.join(root, rel)

if not os.path.exists(path):
    print('ERROR: 找不到 %s' % path)
    sys.exit(1)

src = open(path, encoding='utf-8').read()

MARK = 'WB_FASTBOOTCTL'
if MARK in src:
    print('P-wb-fastbootctl: 已打过补丁，无需改动')
    sys.exit(0)

anchor = 'FASTBOOT_REGISTER("oem reboot-edl", cmd_oem_reboot_edl);'
if anchor not in src:
    print('ERROR: 找不到锚点 %s（源码版本可能变了）' % anchor)
    sys.exit(1)

block = r'''

/* ===== WB_FASTBOOTCTL: 从 PC 终端控制 LK 启动模式（USB fastboot 通道） =====
 * 参数用空格分隔：fastboot oem reboot recovery
 * fastboot 的命令匹配按「前缀 + 空格/冒号边界」，所以 `oem reboot` 可以
 * 带任意子参数；而原来的 `oem reboot-edl` 用 '-' 连接，边界不同，互不冲突。
 */
static void cmd_wb_fastbootctl_reboot(const char *arg, void *data, unsigned sz)
{
	unsigned mode = 0; /* REBOOT_MODE_UNKNOWN -> 正常启动系统 */

	if (arg && arg[0]) {
		if (!strncmp(arg, "system", 6) || !strncmp(arg, "normal", 6)) {
			mode = 0;
		} else if (!strncmp(arg, "recovery", 8)) {
			mode = RECOVERY_MODE;
		} else if (!strncmp(arg, "bootloader", 10) || !strncmp(arg, "fastboot", 8)) {
			mode = FASTBOOT_MODE;
		} else if (!strncmp(arg, "edl", 3)) {
			mode = EMERGENCY_DLOAD;
		}
	}

	dprintf(INFO, "wb-fastbootctl: reboot mode=0x%x\n", mode);
	fastboot_okay("");
	reboot_device(mode);
}
FASTBOOT_REGISTER("oem reboot", cmd_wb_fastbootctl_reboot);

static void cmd_wb_fastbootctl_recovery(const char *arg, void *data, unsigned sz)
{
	dprintf(INFO, "wb-fastbootctl: reboot recovery\n");
	fastboot_okay("");
	reboot_device(RECOVERY_MODE);
}
FASTBOOT_REGISTER("oem reboot-recovery", cmd_wb_fastbootctl_recovery);

static void cmd_wb_fastbootctl_bootloader(const char *arg, void *data, unsigned sz)
{
	dprintf(INFO, "wb-fastbootctl: reboot bootloader\n");
	fastboot_okay("");
	reboot_device(FASTBOOT_MODE);
}
FASTBOOT_REGISTER("oem reboot-bootloader", cmd_wb_fastbootctl_bootloader);

static void cmd_wb_fastbootctl_shutdown(const char *arg, void *data, unsigned sz)
{
	dprintf(INFO, "wb-fastbootctl: shutdown\n");
	fastboot_okay("");
	shutdown_device();
}
FASTBOOT_REGISTER("oem shutdown", cmd_wb_fastbootctl_shutdown);
/* ===== WB_FASTBOOTCTL end ===== */
'''

out = src.replace(anchor, anchor + block, 1)

# strncmp 需要 string.h；LK 有些 include 链不带，显式补上
if '#include <string.h>' not in out:
    inc_anchor = '#include <platform.h>'
    if inc_anchor in out:
        out = out.replace(inc_anchor, inc_anchor + '\n#include <string.h> /* WB_FASTBOOTCTL: strncmp */', 1)

open(path, 'w', encoding='utf-8').write(out)
print('P-wb-fastbootctl: 已应用 %s' % rel)
for line in out.splitlines():
    if 'FASTBOOT_REGISTER' in line and ('wb_' in line or 'reboot-edl' in line):
        print('  ' + line.strip())

#!/usr/bin/env python3
"""给 lk2nd 源码打补丁：32->64 位交接过程诊断（WB64DIAG）。

用法: python3 lk64diag_patch.py <lk2nd源码根目录>

背景：
  64 位 boot.img 刷入后内核第一条指令都不到达（DDR 0x9f000000 仍是训练原值）。
  apanic 的 LK 日志在 logdump 固化之后就断了；而 LK 在固化日志之后还会经历
  target_uninit / enter_critical_section / arch_disable_mmu / scm_elexec_call，
  这些步骤里任何一处挂死，现有日志都无法区分。

方案：
  1) 在 aboot.c 里把 IS_ARM64 判断结果、is_scm_armv8_support() 返回值、
     kernel/dtb 物理地址打印出来，且在 wb_logdump_flush() 之前完成打印，
     所以这些行会被固化进 apanic，下次进 LK 能直接读。
  2) 在 aboot.c 与 scm.c 的关键节点往 DDR 固定地址 0x9f0000f0 写递进标记。
     设备卡死后强制回 LK，用 `fastboot oem debug readl 0x9f0000f0` 读出最后
     一个标记即可定位卡点。标记只在 64 位路径写，不影响 32 位启动。

标记值（0x574236xx = "WB6x"）:
  0x57423640 检测到 ARM64 内核（打印 scm_armv8 之前）
  0x57423641 日志已固化（logdump flush 之后）
  0x57423642 target_uninit() 之后
  0x57423643 enter_critical_section() 之后
  0x57423644 arch_disable_cache/mmu 之后，进入 scm_elexec_call() 之前
  0x57423651 scm_elexec_call() 入口
  0x57423652 老式 scm_call() 即将发出（milestone）
  0x57423653 新式 scm_call2() 即将发出（milestone）
  0x57423654 SMC 返回（若看到说明 SMC 没挂死）
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'lk2nd'
fails = []

MARK = 'WB64DIAG'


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
    if new.count(MARK) < 2:
        fails.append('%s: 标记数量异常 %s' % (tag, relpath))
        return
    open(p, 'w', encoding='utf-8', errors='surrogateescape').write(new)
    print('%s: 已应用 %s' % (tag, relpath))


def replace_once(s, old, new, tag):
    if old not in s:
        fails.append('锚点缺失[%s]: %r' % (tag, old[:60]))
        return s
    return s.replace(old, new, 1)


# ------------------------------------------------------------------ aboot.c
def patch_aboot(s):
    # 1) 定义 DDR 标记宏（typedef 行在所有版本都存在且唯一）
    anchor = 'typedef void entry_func_ptr(unsigned, unsigned, unsigned*);\n'
    code = anchor + '''
/* %s: 32->64 交接进度标记，读 DDR 0x9f0000f0 即可判断卡点 */
#define WB64_MARK_ADDR 0x9f0000f0u
#define WB64_SET(v) do { *(volatile unsigned int *)(WB64_MARK_ADDR) = (unsigned int)(v); } while (0)
''' % MARK
    s = replace_once(s, anchor, code, 'aboot-macro')

    # 2) 在 boot_linux() 开头探测 SCM 能力；打印必须早于 logdump flush。
    anchor = ('\tif (IS_ARM64(kptr))\n'
              '\t\tboot_type |= BOOT_ARM64;\n')
    code = anchor + '''
\tif (IS_ARM64(kptr)) {
\t\tWB64_SET(0x57423640);
\t\tdprintf(INFO, "WB64DIAG: arm64 kernel detected, probing SCM\\n");
\t\t{
\t\t\tint wb64_scm8 = (int)is_scm_armv8_support();
\t\t\tdprintf(INFO, "WB64DIAG: scm_armv8=%d kernel=0x%08x dtb=0x%08x\\n",
\t\t\t\twb64_scm8, (unsigned)(paddr_t)kernel, tags_phys);
\t\t}
\t}
'''
    s = replace_once(s, anchor, code, 'aboot-probe')

    # 3) logdump 固化完成后打标记。注意 lk_logdump_patch.py 把 flush 放在
    #    target_uninit() 之前；此处只认第一次出现。
    anchor = '\twb_logdump_flush();\n'
    code = anchor + '\tif (IS_ARM64(kptr)) WB64_SET(0x57423641);\n'
    s = replace_once(s, anchor, code, 'aboot-after-flush')

    # 4) 后续各阶段标记
    stages = [
        ('\ttarget_uninit();\n', '\tif (IS_ARM64(kptr)) WB64_SET(0x57423642);\n'),
        ('\tenter_critical_section();\n', '\tif (IS_ARM64(kptr)) WB64_SET(0x57423643);\n'),
        ('\tif (IS_ARM64(kptr))\n\t\t/* Jump to a 64bit kernel */\n',
         '\tif (IS_ARM64(kptr)) WB64_SET(0x57423644);\n'
         '\tif (IS_ARM64(kptr))\n\t\t/* Jump to a 64bit kernel */\n'),
    ]
    for old, add in stages:
        s = replace_once(s, old, add + old, 'aboot-stage')
    return s


# -------------------------------------------------------------------- scm.c
def patch_scm(s):
    anchor = '#pragma GCC optimize ("O0")\n'
    code = anchor + '''
/* %s: 与 aboot.c 共用 DDR 0x9f0000f0 进度标记 */
#define WB64_SET(v) do { *(volatile unsigned int *)0x9f0000f0u = (unsigned int)(v); } while (0)
''' % MARK
    s = replace_once(s, anchor, code, 'scm-macro')

    # elexec 函数体内只匹配这几处唯一锚点，不影响其他 SCM 调用
    s = replace_once(s,
                     '\tparam.el1_elr = kernel_entry;\n',
                     '\tparam.el1_elr = kernel_entry;\n'
                     '\tWB64_SET(0x57423651);\n'
                     '\tdprintf(INFO, "WB64DIAG: elexec enter armv8=%d elr=0x%08x x0=0x%08x\\n",\n'
                     '\t\t(int)is_scm_armv8_support(), (unsigned)kernel_entry, (unsigned)dtb_offset);\n',
                     'scm-entry')

    s = replace_once(s,
                     '\t\tscm_call(svc_id, cmd_id, cmd_buf, cmd_len, NULL, 0);\n',
                     '\t\tWB64_SET(0x57423652);\n'
                     '\t\tscm_call(svc_id, cmd_id, cmd_buf, cmd_len, NULL, 0);\n',
                     'scm-old')

    s = replace_once(s,
                     '\t\tscm_arg.x3 = sizeof(el1_system_param);\n\n'
                     '\t\tscm_call2(&scm_arg, NULL);\n',
                     '\t\tscm_arg.x3 = sizeof(el1_system_param);\n'
                     '\t\tWB64_SET(0x57423653);\n\n'
                     '\t\tscm_call2(&scm_arg, NULL);\n',
                     'scm-new')

    s = replace_once(s,
                     '\tdprintf(CRITICAL, "Failed to jump to kernel\\n");\n',
                     '\tWB64_SET(0x57423654);\n'
                     '\tdprintf(CRITICAL, "Failed to jump to kernel\\n");\n',
                     'scm-return')
    return s


patch('app/aboot/aboot.c', patch_aboot, 'P64-aboot')
patch('platform/msm_shared/scm.c', patch_scm, 'P64-scm')

if fails:
    for f in fails:
        print('ERROR: ' + f)
    sys.exit(1)

print('lk64diag_patch: ALL OK')

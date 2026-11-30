#!/usr/bin/env python3
"""
给干净 lk2nd 23.1 打上游 HVC 补丁（msm8916-mainline/lk2nd commit 8d840ad9
"Try jumping to aarch64 kernel in EL2 using hypervisor call"）。

背景：qhypstub 要接管 32->64 切换，LK 必须在发 milestone SMC 之前先发一次 HVC。
不打这个补丁，LK 只会发 SMC 给 TZ，qhypstub 完全不参与（v6 探针已证实）。

本脚本严格照抄上游 8d840ad9 的 4 处改动，用精确锚点替换（不用行号，防偏移）：
  1. scm.h: scmcall_arg 加 uint32_t hvc 字段
  2. scm.c: scm_elexec_call 的 armv8 分支，scm_call2 之前先发一次 HVC
  3. scm.c: 新增 hvc_call_a32()（用 hvc #0 指令）
  4. scm.c: scm_call2 里按 arg->hvc 选 hvc_call_a32 / scm_call_a32，并改日志

每处锚点断言唯一，且断言幂等（已打过则跳过）。

用法: lk2nd_hvc_patch.py <lk2nd 源码根目录>
"""
import sys
import os


def replace_once(src, old, new, where):
    n = src.count(old)
    assert n == 1, "锚点不唯一或缺失: %s (count=%d)" % (where, n)
    return src.replace(old, new, 1)


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    root = sys.argv[1]

    # ---------- 1. scm.h: 加 hvc 字段 ----------
    hp = os.path.join(root, "platform/msm_shared/include/scm.h")
    h = open(hp, "r", encoding="utf-8").read()
    if "uint32_t hvc; /* Make a hypervisor call instead */" in h:
        print("scm.h: 已打过，跳过")
    else:
        old = "\tuint32_t atomic; /* To indicate if its standard or fast call */\n} scmcall_arg;"
        new = ("\tuint32_t atomic; /* To indicate if its standard or fast call */\n"
               "\tuint32_t hvc; /* Make a hypervisor call instead */\n"
               "} scmcall_arg;")
        h = replace_once(h, old, new, "scm.h scmcall_arg")
        open(hp, "w", encoding="utf-8").write(h)
        print("scm.h: 已加 hvc 字段")

    # ---------- scm.c ----------
    cp = os.path.join(root, "platform/msm_shared/scm.c")
    s = open(cp, "r", encoding="utf-8").read()

    if "hvc_call_a32" in s:
        print("scm.c: 已打过，跳过")
        return

    # 2. scm_elexec_call: scm_call2 之前先发 HVC
    old2 = ("\t\tscm_arg.x3 = sizeof(el1_system_param);\n"
            "\n"
            "\t\tscm_call2(&scm_arg, NULL);\n")
    new2 = ("\t\tscm_arg.x3 = sizeof(el1_system_param);\n"
            "\n"
            "\t\t/* First try a hypervisor call to jump to EL2 if supported */\n"
            "\t\tscm_arg.hvc = true;\n"
            "\t\tscm_call2(&scm_arg, NULL);\n"
            "\n"
            "\t\tdprintf(INFO, \"Falling back to SCM call\\n\");\n"
            "\t\tscm_arg.hvc = false;\n"
            "\t\tscm_call2(&scm_arg, NULL);\n")
    s = replace_once(s, old2, new2, "scm_elexec_call HVC first")

    # 3. 新增 hvc_call_a32()，插在 scm_call2 定义之前
    hvc_fn = r'''
static uint32_t hvc_call_a32(uint32_t x0, uint32_t x1, uint32_t x2, uint32_t x3, uint32_t x4, uint32_t x5, scmcall_ret *ret)
{
	register uint32_t r0 __asm__("r0") = x0;
	register uint32_t r1 __asm__("r1") = x1;
	register uint32_t r2 __asm__("r2") = x2;
	register uint32_t r3 __asm__("r3") = x3;
	register uint32_t r4 __asm__("r4") = x4;
	register uint32_t r5 __asm__("r5") = x5;

	do {
		__asm__ volatile(
			__asmeq("%0", "r0")
			__asmeq("%1", "r1")
			__asmeq("%2", "r2")
			__asmeq("%3", "r3")
			__asmeq("%4", "r0")
			__asmeq("%5", "r1")
			__asmeq("%6", "r2")
			__asmeq("%7", "r3")
			__asmeq("%8", "r4")
			__asmeq("%9", "r5")
			".cpu   cortex-a7\n"
			"hvc    #0  @ switch to hypervisor\n"
			: "=r" (r0), "=r" (r1), "=r" (r2), "=r" (r3)
			: "r" (r0), "r" (r1), "r" (r2), "r" (r3), "r" (r4), "r" (r5));
	} while(r0 == 1);

	if (ret)
	{
		ret->x1 = r1;
		ret->x2 = r2;
		ret->x3 = r3;
	}

	return r0;
}

'''
    anchor3 = "uint32_t scm_call2(scmcall_arg *arg, scmcall_ret *ret)\n"
    s = replace_once(s, anchor3, hvc_fn + anchor3, "hvc_call_a32 insert")

    # 4. scm_call2 里按 arg->hvc 分派 + 改日志
    old4 = "\trc = scm_call_a32(arg->x0, arg->x1, arg->x2, arg->x3, arg->x4, x5, ret);\n"
    new4 = ("\tif (arg->hvc)\n"
            "\t\trc = hvc_call_a32(arg->x0, arg->x1, arg->x2, arg->x3, arg->x4, x5, ret);\n"
            "\telse\n"
            "\t\trc = scm_call_a32(arg->x0, arg->x1, arg->x2, arg->x3, arg->x4, x5, ret);\n")
    s = replace_once(s, old4, new4, "scm_call2 dispatch")

    old5 = '\t\tdprintf(CRITICAL, "SCM call: 0x%x failed with :%x\\n", arg->x0, rc);\n'
    new5 = '\t\tdprintf(CRITICAL, "%s call: 0x%x failed with :%x\\n", arg->hvc ? "HVC" : "SCM", arg->x0, rc);\n'
    s = replace_once(s, old5, new5, "scm_call2 log")

    open(cp, "w", encoding="utf-8").write(s)
    print("scm.c: HVC 补丁已应用（elexec 先 HVC + hvc_call_a32 + 分派 + 日志）")


if __name__ == "__main__":
    main()

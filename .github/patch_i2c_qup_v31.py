#!/usr/bin/env python3
"""v31 诊断补丁：在 i2c-qup 传输完成路径打印 bus_err/qup_err 原始硬件状态。

目的：定位 goodix GT970 @0x14 的 -ENXIO(NACK) 究竟发生在 START/地址/数据哪一段。
现有 qup_i2c_wait_for_complete() 直接用 bus_err & QUP_I2C_NACK_FLAG 算返回值，
但从不打印 bus_err/qup_err 原始值——这是盲点。本补丁加一条 dev_info（KERN_INFO，
cmdline 有 loglevel=8 + ignore_loglevel，能回显到 ttyGS0/kmsg）。

只用 dev_info，不用 dev_dbg，避免 dynamic debug 未编进该位置的坑。
只在 ret 非 0（失败）时打印，避免刷屏。

用法: patch_i2c_qup_v31.py path/to/i2c-qup.c
"""
import sys

path = sys.argv[1]
src = open(path).read()

OLD = """\tif (qup->bus_err || qup->qup_err)
\t\tret =  (qup->bus_err & QUP_I2C_NACK_FLAG) ? -ENXIO : -EIO;

\treturn ret;
}"""

NEW = """\tif (qup->bus_err || qup->qup_err)
\t\tret =  (qup->bus_err & QUP_I2C_NACK_FLAG) ? -ENXIO : -EIO;

\t/* v31 diag: 传输级错误状态，定位 NACK 发生在哪个阶段 */
\tif (ret) {
\t\tdev_info(qup->dev,
\t\t\t "WBQUP diag addr=0x%02x flags=0x%02x len=%d left=%lu "
\t\t\t "bus_err=0x%08x nack=%d qup_err=0x%08x ret=%d\\n",
\t\t\t msg ? msg->addr : 0, msg ? msg->flags : 0,
\t\t\t msg ? msg->len : -1, left,
\t\t\t qup->bus_err, !!(qup->bus_err & QUP_I2C_NACK_FLAG),
\t\t\t qup->qup_err, ret);
\t}

\treturn ret;
}"""

if OLD not in src:
    print("ERROR: anchor not found in %s" % path)
    sys.exit(1)

# 确认唯一锚点
cnt = src.count(OLD)
if cnt != 1:
    print("ERROR: expected 1 anchor, found %d" % cnt)
    sys.exit(1)

src = src.replace(OLD, NEW)
open(path, "w").write(src)
print("patched %s: WBQUP diag inserted in qup_i2c_wait_for_complete()" % path)

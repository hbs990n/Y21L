#!/usr/bin/env python3
"""v33 诊断补丁：在 i2c-qup ISR 中，mask 之前打印 QUP_I2C_STATUS 原始值。

背景：
  v31 在 qup_i2c_wait_for_complete() 打印的 qup->bus_err 是 ISR 里
  `bus_err &= I2C_STATUS_ERROR_MASK (0x38000fc)` 之后的值。
  该 mask **不包含** bit9(BUS_MASTER/MASTER_EN)、bit26(SDA)、bit27(SCL)，
  所以 SDA/SCL 实时电平根本没被采集 —— 无法判断 NACK 瞬间总线是否被拉住。

本补丁：
  在 qup_i2c_interrupt() 里 readl() 之后、mask 之前，打印原始 status，
  并解码 SDA(bit26)/SCL(bit27)/MASTER_EN(bit9)/NACK(bit3) 四个关键位。
  限流 8 次（启动期 goodix probe 只有 1~2 次传输，足够），避免刷屏。

用法: patch_i2c_qup_v33.py path/to/i2c-qup.c
"""
import sys

path = sys.argv[1]
src = open(path).read()

# --- 1) 函数内加限流计数器 ---
OLD_DECL = """	u32 bus_err;
	u32 qup_err;
	u32 opflags;

	bus_err = readl(qup->base + QUP_I2C_STATUS);"""

NEW_DECL = """	u32 bus_err;
	u32 qup_err;
	u32 opflags;
	static int wbqup_raw_cnt;

	bus_err = readl(qup->base + QUP_I2C_STATUS);"""

# --- 2) mask 之前打印原始值 ---
OLD_MASK = """	bus_err &= I2C_STATUS_ERROR_MASK;
	qup_err &= QUP_STATUS_ERROR_FLAGS;"""

NEW_MASK = """	/* v33 diag: mask 之前的原始 QUP_I2C_STATUS
	 * bit9  = MASTER_EN    bit26 = SDA(1=high)   bit27 = SCL(1=high)
	 * bit3  = NACK         bit24/25 未命名
	 */
	if (bus_err && wbqup_raw_cnt < 8) {
		dev_info(qup->dev,
			 "WBQUP raw#%d status=0x%08x SDA=%d SCL=%d MASTER_EN=%d NACK=%d qup_err=0x%08x opflags=0x%08x\\n",
			 wbqup_raw_cnt++, bus_err,
			 !!(bus_err & 0x04000000), !!(bus_err & 0x08000000),
			 !!(bus_err & 0x00000200), !!(bus_err & 0x00000008),
			 qup_err, opflags);
	}

	bus_err &= I2C_STATUS_ERROR_MASK;
	qup_err &= QUP_STATUS_ERROR_FLAGS;"""

for name, old in (("decl", OLD_DECL), ("mask", OLD_MASK)):
    c = src.count(old)
    if c != 1:
        print("ERROR: anchor '%s' found %d times (expect 1)" % (name, c))
        sys.exit(1)

src = src.replace(OLD_DECL, NEW_DECL).replace(OLD_MASK, NEW_MASK)
open(path, "w").write(src)
print("patched %s: WBQUP raw ISR dump inserted" % path)

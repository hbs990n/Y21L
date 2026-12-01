#!/usr/bin/env python3
"""v21: 在 goodix.c 的 goodix_ts_probe 开头注入 I2C 总线扫描探针。

扫描 blsp_i2c5 总线上 0x08..0x77 所有 7-bit 地址，
把有 ACK 的地址位图写到 DDR 0x9f0005e0（16 words = 128 地址位图），
同时把扫描计数/版本写到 0x9f0005dc。
"""
import sys

path = sys.argv[1] if len(sys.argv) > 1 else 'mlinux64'
gp = path + '/drivers/input/touchscreen/goodix.c'
s = open(gp).read()

if 'WB64_I2CSCAN' in s:
    print('goodix.c: WB64_I2CSCAN already present, skip')
    sys.exit(0)

anchor = ('static int goodix_ts_probe(struct i2c_client *client)\n'
          '{\n'
          '\tstruct goodix_ts_data *ts;\n'
          '\tconst char *cfg_name;\n'
          '\tint error;\n')

scan = r'''
/* WB64_I2CSCAN v21: scan whole I2C bus, ACK bitmap -> DDR 0x9f0005e0 */
static void wb64_i2c_scan(struct i2c_client *client)
{
	volatile unsigned int *bitmap =
		(volatile unsigned int *)__va(0x9f0005e0UL);
	int addr;
	u8 data;
	struct i2c_msg msg;

	bitmap[0] = 0x5343414eUL; /* 'SCAN' magic */
	for (addr = 0x08; addr < 0x78; addr++) {
		msg.addr = addr;
		msg.flags = I2C_M_RD;
		msg.len = 1;
		msg.buf = &data;
		if (i2c_transfer(client->adapter, &msg, 1) == 1)
			bitmap[1 + (addr >> 5)] |= (1U << (addr & 31));
	}
	bitmap[0] = 0x5343414eUL | 0x444f4e45UL; /* done marker */
}
'''

if s.count(anchor) != 1:
    print('ERROR: goodix_ts_probe anchor count=%d' % s.count(anchor))
    sys.exit(1)
s = s.replace(anchor, scan + '\n' + anchor, 1)

# 在 probe 第一行调用扫描
call_anchor = anchor + '\n\tdev_dbg(&client->dev, "I2C Address: 0x%02x\\n", client->addr);'
call_new = (anchor + '\n'
            '\t/* WB64_I2CSCAN: dump bus ACK bitmap first */\n'
            '\twb64_i2c_scan(client);\n'
            '\tdev_dbg(&client->dev, "I2C Address: 0x%02x\\n", client->addr);')
if s.count(call_anchor) != 1:
    print('ERROR: call anchor count=%d' % s.count(call_anchor))
    sys.exit(1)
s = s.replace(call_anchor, call_new, 1)

# 加 __va 的 include
if '#include <asm/memory.h>' not in s:
    s = s.replace('#include <linux/kernel.h>',
                  '#include <asm/memory.h>\n#include <linux/kernel.h>', 1)

open(gp, 'w').write(s)
print('goodix.c: WB64_I2CSCAN injected -> DDR 0x9f0005e0')

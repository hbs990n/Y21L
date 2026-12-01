#!/usr/bin/env python3
"""v22: 在 goodix.c 的 goodix_ts_probe 开头注入轻量 I2C 双地址探测。

只探测 0x14(goodix) 和 0x20(synaptics) 两个地址，各一次 i2c_transfer 读，
把返回值写到 DDR，避免 v21 全总线扫描（112 次传输）拖死启动。

DDR 布局 @ 0x9f0005e0:
  word0 = 0x50524f42 ('PROB') magic
  word1 = i2c_transfer(0x14) 返回值（有符号 int 的位模式）
  word2 = i2c_transfer(0x20) 返回值
  word3 = 0x444f4e45 ('DONE') 完成标记
  word4 = client->addr（实际 probe 地址）
"""
import sys

path = sys.argv[1] if len(sys.argv) > 1 else 'mlinux64'
gp = path + '/drivers/input/touchscreen/goodix.c'
s = open(gp).read()

if 'WB64_IPROBE' in s:
    print('goodix.c: WB64_IPROBE already present, skip')
    sys.exit(0)

anchor = ('static int goodix_ts_probe(struct i2c_client *client)\n'
          '{\n'
          '\tstruct goodix_ts_data *ts;\n'
          '\tconst char *cfg_name;\n'
          '\tint error;\n')

probe = r'''
/* WB64_IPROBE v22: probe only 0x14 and 0x20, result -> DDR 0x9f0005e0 */
static void wb64_iprobe(struct i2c_client *client)
{
	volatile unsigned int *r =
		(volatile unsigned int *)__va(0x9f0005e0UL);
	u8 data;
	struct i2c_msg msg;
	int ret;

	r[0] = 0x50524f42UL; /* 'PROB' */
	r[4] = (unsigned int)client->addr;
	msg.flags = I2C_M_RD;
	msg.len = 1;
	msg.buf = &data;

	msg.addr = 0x14;
	ret = i2c_transfer(client->adapter, &msg, 1);
	r[1] = (unsigned int)ret;

	msg.addr = 0x20;
	ret = i2c_transfer(client->adapter, &msg, 1);
	r[2] = (unsigned int)ret;

	r[3] = 0x444f4e45UL; /* 'DONE' */
}
'''

if s.count(anchor) != 1:
    print('ERROR: goodix_ts_probe anchor count=%d' % s.count(anchor))
    sys.exit(1)
s = s.replace(anchor, probe + '\n' + anchor, 1)

call_anchor = anchor + '\n\tdev_dbg(&client->dev, "I2C Address: 0x%02x\\n", client->addr);'
call_new = (anchor + '\n'
            '\t/* WB64_IPROBE: probe 0x14/0x20 first */\n'
            '\twb64_iprobe(client);\n'
            '\tdev_dbg(&client->dev, "I2C Address: 0x%02x\\n", client->addr);')
if s.count(call_anchor) != 1:
    print('ERROR: call anchor count=%d' % s.count(call_anchor))
    sys.exit(1)
s = s.replace(call_anchor, call_new, 1)

if '#include <asm/memory.h>' not in s:
    s = s.replace('#include <linux/kernel.h>',
                  '#include <asm/memory.h>\n#include <linux/kernel.h>', 1)

open(gp, 'w').write(s)
print('goodix.c: WB64_IPROBE injected -> DDR 0x9f0005e0')

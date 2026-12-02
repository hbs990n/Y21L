#!/usr/bin/env python3
"""v34 patch: GT970 供电电压 + 复位/地址 联合矩阵探针。

背景（v31/v33 已确证的硬事实）：
- i2c-qup 侧完全正常：qup_err=0，raw STATUS 里 SDA=1 SCL=1（总线空闲、上拉正常），
  但 NACK=1，ret=-6 ENXIO。
- v23 全总线 128 地址扫描：i2c-4(78b9000) 零 ACK。=> 芯片在总线上完全沉默，
  不是“地址选错”，而是芯片根本没工作。
- 原厂 DTB: goodix@14 { avdd-supply=l16; vdd-supply=l16; }，原厂 l16 节点在 DT 里
  没有 min/max（用 RPM 固件默认值），而主线 v24 DTS 把 l16 钉死 1.8V。
  GT9xx 的 AVDD 典型 2.8V —— 若真被压到 1.8V，芯片内部不工作 → 全地址 NACK，
  与所有已观测现象完全吻合。

本 patch 在 probe 里（regulators 已 enable、正常 reset 之前）插入一次矩阵实测：
  对 AVDD28 依次 set_voltage 到 {1.8, 2.7, 2.8, 2.85, 3.0, 3.3}V，
  每档做一次原厂 gtp_reset_guitar 风格复位（RST 低 20ms → INT 高选 0x14 →
  RST 高 → 60ms → INT 低 50ms → 切回输入），然后：
    a) 用真实 client(0x14) 读 GOODIX_REG_ID(0x8140)，打印 ret 与 ID 字节；
    b) 再用裸 i2c_transfer 探 0x5d / 0xba 是否有人 ACK。
  最后把 AVDD 停在 2.8V，交回正常 probe 流程（goodix_reset + i2c_test）。

打印前缀统一 `WBV34`，loglevel=info，loglevel=8 下完整回显。

严格锚点：找不到/多处即报错退出。
"""
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "mlinux64/drivers/input/touchscreen/goodix.c"
src = open(path, "r", encoding="utf-8").read()

if "WBV34" in src:
    print("goodix.c: WBV34 already present, skip")
    sys.exit(0)

PROBE_SIG = "static int goodix_ts_probe(struct i2c_client *client)"
RESET_LABEL = "reset:\n\tif (ts->reset_controller_at_probe) {"

if src.count(PROBE_SIG) != 1:
    sys.exit("FATAL: probe signature count=%d" % src.count(PROBE_SIG))
if src.count(RESET_LABEL) != 1:
    sys.exit("FATAL: reset label count=%d" % src.count(RESET_LABEL))

helper = r'''/* WBV34: AVDD 电压 x 复位/地址 联合矩阵（只做诊断，跑完仍交回正常流程） */
static void wb34_vdd_matrix(struct goodix_ts_data *ts)
{
	static const int volts[] = { 1800000, 2700000, 2800000, 2850000, 3000000, 3300000 };
	static const u16 alt_addrs[] = { 0x5d, 0xba };
	u8 idbuf[2] = { 0, 0 };
	int i, j, sv, cur, rd;

	dev_info(&ts->client->dev,
		 "WBV34 start: addr=0x%02x avdd=%d uV(en=%d) vddio=%d uV(en=%d)\n",
		 ts->client->addr,
		 regulator_get_voltage(ts->avdd28), regulator_is_enabled(ts->avdd28),
		 regulator_get_voltage(ts->vddio), regulator_is_enabled(ts->vddio));

	for (i = 0; i < ARRAY_SIZE(volts); i++) {
		sv = regulator_set_voltage(ts->avdd28, volts[i], volts[i]);
		msleep(30);
		cur = regulator_get_voltage(ts->avdd28);

		/* 原厂 gtp_reset_guitar：RST 低 20ms，期间 INT 高选 0x14 */
		gpiod_direction_output(ts->gpiod_rst, 0);
		msleep(20);
		gpiod_direction_output(ts->gpiod_int, 1);
		usleep_range(100, 2000);
		gpiod_direction_output(ts->gpiod_rst, 1);
		msleep(60);
		gpiod_direction_output(ts->gpiod_int, 0);
		msleep(50);
		gpiod_direction_input(ts->gpiod_int);

		idbuf[0] = 0;
		idbuf[1] = 0;
		rd = goodix_i2c_read(ts->client, GOODIX_REG_ID, idbuf, 2);
		dev_info(&ts->client->dev,
			 "WBV34 req=%d setrv=%d avdd=%d read14=%d id=%02x%02x\n",
			 volts[i], sv, cur, rd,
			 rd ? 0 : idbuf[0], rd ? 0 : idbuf[1]);

		for (j = 0; j < ARRAY_SIZE(alt_addrs); j++) {
			struct i2c_msg msg;
			u8 b = 0;

			msg.addr = alt_addrs[j];
			msg.flags = I2C_M_RD;
			msg.len = 1;
			msg.buf = &b;
			rd = i2c_transfer(ts->client->adapter, &msg, 1);
			dev_info(&ts->client->dev,
				 "WBV34 alt addr=0x%02x acks=%d\n",
				 alt_addrs[j], rd);
		}
		msleep(20);
	}

	sv = regulator_set_voltage(ts->avdd28, 2800000, 2800000);
	dev_info(&ts->client->dev,
		 "WBV34 done: leave avdd at %d uV (setrv=%d)\n",
		 regulator_get_voltage(ts->avdd28), sv);
}

'''

src = src.replace(PROBE_SIG, helper + PROBE_SIG, 1)
src = src.replace(RESET_LABEL, "wb34_vdd_matrix(ts);\n\n" + RESET_LABEL, 1)

open(path, "w", encoding="utf-8").write(src)
print("PATCHED %s" % path)
print("  wb34_vdd_matrix(): 6 档 AVDD 电压 x 原厂 guitar 复位 x 0x14/0x5d/0xba 地址探测")

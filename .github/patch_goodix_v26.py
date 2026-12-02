#!/usr/bin/env python3
"""v26 patch (方案 A'): 去掉 goodix 复位时对 INT 引脚的地址选择驱动。

背景 / 证据：
- v24: probe 0.44s 读 ID 0x8140 -> -6 NACK（2x20ms 重试）
- v25: 30x50ms 重试共 1.6s，30 次全 -6 NACK -> 排除"上电等待不足"
- 原厂 GT970: gtp_reset_guitar() 纯 reset GPIO，146ms 后读到 IC 970_103d，
  INT 引脚不参与 I2C 地址选择，始终保持输入。
- 主线 goodix_reset():
    goodix_reset_no_int_sync() 里 goodix_irq_direction_output(ts, addr==0x14)
    会把 INT(gpio13) 从输入强切成输出高（选 0x14 地址），
    随后 goodix_int_sync() 又拉低 50ms 再切回输入。
  若 GT970 不支持这套 INT 选地址机制，.reset 期间的 INT 电平翻转
  会让芯片进入错误地址态（0xBA/0x5D）或干扰其内部初始化 -> 全程 NACK。

patch: 把 goodix_reset() 换成纯 RST 脉冲（拉低 20ms -> 拉高 -> 等 60ms），
       完全不碰 INT 引脚，贴近原厂 gtp_reset_guitar 行为。
       goodix_reset_no_int_sync() 保留不动（其他调用路径仍可用）。

严格匹配：只替换 goodix_reset() 函数体一处，找不到/多处即报错退出。
"""
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "mlinux64/drivers/input/touchscreen/goodix.c"
src = open(path, "r", encoding="utf-8").read()

sig = "static int goodix_reset(struct goodix_ts_data *ts)"
start = src.find(sig)
if start < 0:
    sys.exit("FATAL: goodix_reset signature not found in %s" % path)
if src.count(sig) != 1:
    sys.exit("FATAL: goodix_reset signature appears %d times" % src.count(sig))

b = src.find("{", start)
depth = 0
end = -1
for i in range(b, len(src)):
    if src[i] == "{":
        depth += 1
    elif src[i] == "}":
        depth -= 1
        if depth == 0:
            end = i + 1
            break
if end < 0:
    sys.exit("FATAL: closing brace of goodix_reset not found")

old = src[start:end]
for needle in ("goodix_reset_no_int_sync", "goodix_int_sync"):
    if needle not in old:
        sys.exit("FATAL: expected %r not in goodix_reset body" % needle)

new = """static int goodix_reset(struct goodix_ts_data *ts)
{
\tint error;

\t/* v26 (A'): GT970 用原厂 gtp_reset_guitar 风格的纯 RST 复位。
\t * 主线原实现会在 reset 期间把 INT 从输入切成输出做地址选择，
\t * GT970 不认这套机制 -> 全程 NACK。这里彻底不碰 INT 引脚。 */
\terror = gpiod_direction_output(ts->gpiod_rst, 0);
\tif (error)
\t\tgoto error;
\tmsleep(20);

\terror = gpiod_direction_output(ts->gpiod_rst, 1);
\tif (error)
\t\tgoto error;
\tmsleep(60);

\treturn 0;

error:
\tdev_err(&ts->client->dev, "Controller reset failed (v26 pure-rst).\\n");
\treturn error;
}"""

out = src[:start] + new + src[end:]
open(path, "w", encoding="utf-8").write(out)

print("PATCHED %s" % path)
print("  goodix_reset(): no INT address-select, pure RST pulse 20ms low + 60ms high")
print("  goodix_reset_no_int_sync() left intact (other callers unaffected)")

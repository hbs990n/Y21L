#!/usr/bin/env python3
"""v37 patch: 把 Y23L 底部三颗电容键翻译成 KEY_MENU / KEY_HOME / KEY_BACK。

背景（v36 实测）：
  《饥荒》用的这台 vivo Y21L 触摸 IC 是 GT970，firmware **不走** GT9xx 的
  key bitmask（报告头 data[0] & 0x10 = GOODIX_HAVE_KEY 一直为 0），而是把屏幕
  下方那三颗电容键当成普通触摸点上报：
     y 落在 860..931（屏幕只有 0..853，这是面板下沿的扩展区）
     x 三个簇：≈100（左） / ≈270（中） / ≈430（右）
  主线 goodix.c 只会把它们当手指画在屏幕外，用户态看不到任何按键。

本 patch 只改 drivers/input/touchscreen/goodix.c：
  1) 在 goodix_process_events() 里，按坐标判断触点是否落在按键区，
     是则不发 ABS，改发 KEY_MENU(左) / KEY_HOME(中) / KEY_BACK(右)；
  2) probe 里给这三个 key 注册 capability；
  3) 打印 WB37 日志（每次按键变化一行），便于串口核对。
"""
import sys

PATH = sys.argv[1] if len(sys.argv) > 1 else 'mlinux64/drivers/input/touchscreen/goodix.c'
s = open(PATH).read()

# ---------- 1) 插入按键映射辅助函数 ----------
anchor_fn = """/**
 * goodix_process_events - Process incoming events
"""
helper = """/*
 * v37: Y23L 底部三颗电容键（触摸面板下沿扩展区，非屏幕显示区）
 *   y >= 860 且 x 三档 => 左 KEY_MENU / 中 KEY_HOME / 右 KEY_BACK
 * 触发条件说明见 patch_goodix_v37.py 头部注释。
 */
#define WB37_KEY_Y_MIN	860
#define WB37_KEY_X_MID	185	/* x < 185 -> 左键 */
#define WB37_KEY_X_HI	350	/* x < 350 -> 中键，否则右键 */

static int wb37_last_key;

static int wb37_key_from_xy(int x, int y)
{
	if (y < WB37_KEY_Y_MIN)
		return 0;
	if (x < WB37_KEY_X_MID)
		return KEY_MENU;
	if (x < WB37_KEY_X_HI)
		return KEY_HOME;
	return KEY_BACK;
}

"""
assert anchor_fn in s, 'anchor: goodix_process_events doc'
assert 'wb37_key_from_xy' not in s
s = s.replace(anchor_fn, helper + anchor_fn, 1)

# ---------- 2) 改写触点上报循环 ----------
old_loop = """	for (i = 0; i < touch_num; i++)
		if (ts->contact_size == 9)
			goodix_ts_report_touch_9b(ts,
				&point_data[1 + ts->contact_size * i]);
		else
			goodix_ts_report_touch_8b(ts,
				&point_data[1 + ts->contact_size * i]);
"""
new_loop = """	{
		int wb37_key = 0;

		for (i = 0; i < touch_num; i++) {
			u8 *cd = &point_data[1 + ts->contact_size * i];
			int px, py, k;

			if (ts->contact_size == 9) {
				px = get_unaligned_le16(&cd[3]);
				py = get_unaligned_le16(&cd[5]);
			} else {
				px = get_unaligned_le16(&cd[1]);
				py = get_unaligned_le16(&cd[3]);
			}

			k = wb37_key_from_xy(px, py);
			if (k) {
				/* 落在底部按键区：不发 ABS，交给按键逻辑 */
				wb37_key = k;
				continue;
			}

			if (ts->contact_size == 9)
				goodix_ts_report_touch_9b(ts, cd);
			else
				goodix_ts_report_touch_8b(ts, cd);
		}

		if (wb37_key != wb37_last_key) {
			if (wb37_last_key)
				input_report_key(ts->input_dev, wb37_last_key, 0);
			if (wb37_key)
				input_report_key(ts->input_dev, wb37_key, 1);
			pr_info("WB37 key %d -> %d\\n", wb37_last_key, wb37_key);
			wb37_last_key = wb37_key;
		}
	}
"""
assert old_loop in s, 'anchor: report loop'
s = s.replace(old_loop, new_loop, 1)

# ---------- 3) probe 里注册按键 capability ----------
anchor_cap = """		input_set_capability(ts->input_dev, EV_KEY, ts->keymap[i]);
	}
"""
new_cap = """		input_set_capability(ts->input_dev, EV_KEY, ts->keymap[i]);
	}

	/* v37: Y23L 底部三颗电容键（坐标区映射，见 wb37_key_from_xy） */
	input_set_capability(ts->input_dev, EV_KEY, KEY_MENU);
	input_set_capability(ts->input_dev, EV_KEY, KEY_HOME);
	input_set_capability(ts->input_dev, EV_KEY, KEY_BACK);
"""
assert anchor_cap in s, 'anchor: keymap cap loop'
s = s.replace(anchor_cap, new_cap, 1)

open(PATH, 'w').write(s)
print('v37 patched: %s' % PATH)

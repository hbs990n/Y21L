#!/usr/bin/env python3
"""v25 patch: widen goodix_i2c_test retry window.

v24 evidence: probe enables l16/l6 at 0.35s, reads ID reg 0x8140 at 0.44s
(only ~90ms later) -> -6 NACK. Vendor driver reads the chip 146ms after
reset successfully. Mainline goodix_i2c_test retries only 2x20ms = 40ms.

This script patches ONLY the body of goodix_i2c_test() in
drivers/input/touchscreen/goodix.c:
    while (retry++ < 2)  ->  while (retry++ < 30)
    msleep(20)           ->  msleep(50)   (inside that function only)
=> max ~1.5s of retries, covering PMIC ramp + controller power-on reset.

Refuses to proceed if the expected source shape is not found (fail loudly
instead of silently building an unpatched kernel).
"""
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "mlinux64/drivers/input/touchscreen/goodix.c"
src = open(path, "r", encoding="utf-8").read()

sig = "static int goodix_i2c_test(struct i2c_client *client)"
start = src.find(sig)
if start < 0:
    sys.exit("FATAL: goodix_i2c_test signature not found in %s" % path)

# brace-match to isolate this function body
b = src.find("{", start)
if b < 0:
    sys.exit("FATAL: opening brace of goodix_i2c_test not found")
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
    sys.exit("FATAL: closing brace of goodix_i2c_test not found")

body = src[start:end]
for needle in ("while (retry++ < 2)", "msleep(20)"):
    if body.count(needle) != 1:
        sys.exit("FATAL: %r appears %d times in goodix_i2c_test (expect 1)" %
                 (needle, body.count(needle)))

new_body = body.replace("while (retry++ < 2)", "while (retry++ < 30)")
new_body = new_body.replace("msleep(20)", "msleep(50)")
if new_body == body:
    sys.exit("FATAL: patch produced no change")
if "retry++ < 30" not in new_body or "msleep(50)" not in new_body:
    sys.exit("FATAL: post-patch verification failed")

out = src[:start] + new_body + src[end:]
open(path, "w", encoding="utf-8").write(out)

print("PATCHED %s" % path)
print("  while (retry++ < 2) -> while (retry++ < 30)")
print("  msleep(20) -> msleep(50)  [goodix_i2c_test body only]")
print("  max retry window ~1.5s (was ~40ms)")

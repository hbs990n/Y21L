#!/usr/bin/env python3
"""对 lk2nd 源码打本地补丁（幂等，可重复运行）。

用法: python3 lk2nd_patch.py <lk2nd源码根目录>

当前补丁:
  P1 日志环形缓冲 4 KiB -> 64 KiB
     原版 platform/msm_shared/debug.c 里 LK_LOG_BUF_SIZE 默认 4096，
     实测 oem log 抓到 3808 字节就到顶（环被绕回覆盖），
     启动初期的关键行全被冲掉。放大到 64 KiB。
"""
import os
import re
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'lk2nd'
fails = []


def patch(relpath, fn, tag):
    p = os.path.join(root, relpath)
    if not os.path.exists(p):
        fails.append('%s: 文件不存在 %s' % (tag, relpath))
        return
    s = open(p).read()
    new = fn(s)
    if new == s:
        print('%s: 无需改动（已打过或未匹配） %s' % (tag, relpath))
        return
    open(p, 'w').write(new)
    print('%s: 已应用 %s' % (tag, relpath))


# ---------------- P1: 放大日志环 ----------------
def p1(s):
    if 'WB_LOG_BUF_64K' in s:
        return s
    pat = re.compile(r'#define\s+LK_LOG_BUF_SIZE\s+\(4096\)[^\n]*')
    if not pat.search(s):
        return s
    return pat.sub(
        '#define LK_LOG_BUF_SIZE    (64 * 1024) /* WB_LOG_BUF_64K: 4K->64K, '
        '启动初期日志不再被环回冲掉 */', s, count=1)


patch('platform/msm_shared/debug.c', p1, 'P1')

if fails:
    for f in fails:
        print('ERROR: ' + f)
    sys.exit(1)

# 打点确认
p = os.path.join(root, 'platform/msm_shared/debug.c')
if os.path.exists(p):
    for line in open(p):
        if 'LK_LOG_BUF_SIZE' in line and 'define' in line:
            print('  当前: ' + line.strip())

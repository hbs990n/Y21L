#!/usr/bin/env python3
"""给 lk2nd/lk1st 的 fastboot 大包收发路径加诊断日志 + 超时自动固化日志。

v2（安全版）相对 v1 的修复：
  - **删除 req_complete() 里的 dprintf**：USB 完成回调上下文打日志会死锁，
    txn_done 永远不 signal，导致连 getvar 都超时（v1 实测回归）。
  - chunk 日志降频：每 64KB 一条，避免 7.7MB 镜像产生 15000 行日志把 UART 拖垮。
  - 保留 event_wait_timeout(3s) + 失败时 wb_fb_dump_logs()：
    大包卡死时单线程挂起，oem log 读不到，只能靠超时把日志固化到 apanic。

其余只在线程上下文打日志：cmd_download / fastboot_ack / 命令循环 /
hsusb_usb_read/write 的 ENTER 与错误分支。

用法: python3 lk_fastboot_diag_patch.py <lk2nd源码根目录>
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'lk2nd'
fails = []


def patch(relpath, transforms, tag):
    p = os.path.join(root, relpath)
    if not os.path.exists(p):
        fails.append('%s: 文件不存在 %s' % (tag, relpath))
        return
    s = open(p).read()
    if 'WB_FB_DIAG' in s:
        print('%s: 已打过（幂等跳过） %s' % (tag, relpath))
        return
    orig = s
    for name, old, new in transforms:
        if old not in s:
            fails.append('%s: 锚点未命中 [%s] %s' % (tag, name, relpath))
            continue
        s = s.replace(old, new, 1)
    if s == orig:
        return
    open(p, 'w').write(s)
    print('%s: 已应用 %s' % (tag, relpath))


FB = 'app/aboot/fastboot.c'
AB = 'app/aboot/aboot.c'

# ---------------------------------------------------------------- fastboot.c
fb_transforms = []

fb_transforms.append(('extern',
    '#include "fastboot.h"\n',
    '#include "fastboot.h"\n\n'
    '/* WB_FB_DIAG */\n'
    'extern void wb_fb_dump_logs(void);\n'))

# 注意：故意不打 req_complete()。回调上下文 dprintf 会死锁（v1 已证实）。

fb_transforms.append(('read_enter',
    'static int hsusb_usb_read(void *_buf, unsigned len)\n'
    '{\n'
    '\tint r;\n',
    'static int hsusb_usb_read(void *_buf, unsigned len)\n'
    '{\n'
    '\tint r;\n'
    '\tunsigned wb_done = 0;\n'
    '\tdprintf(ALWAYS, "WB_FB: read ENTER len=%u buf=%p state=%u\\n",\n'
    '\t\tlen, _buf, fastboot_state);\n'))

fb_transforms.append(('read_loop',
    '\t\tr = udc_request_queue(out, req);\n'
    '\t\tif (r < 0) {\n'
    '\t\t\tdprintf(INFO, "usb_read() queue failed\\n");\n'
    '\t\t\tgoto oops;\n'
    '\t\t}\n'
    '\t\tevent_wait(&txn_done);\n'
    '\n'
    '\t\tif (txn_status < 0) {\n'
    '\t\t\tdprintf(INFO, "usb_read() transaction failed\\n");\n'
    '\t\t\tgoto oops;\n'
    '\t\t}\n',
    '\t\tr = udc_request_queue(out, req);\n'
    '\t\tif (r < 0) {\n'
    '\t\t\tdprintf(CRITICAL, "WB_FB: read queue FAIL r=%d done=%u\\n", r, wb_done);\n'
    '\t\t\tgoto oops;\n'
    '\t\t}\n'
    '\t\tif (event_wait_timeout(&txn_done, 3000) != 0) {\n'
    '\t\t\tdprintf(CRITICAL, "WB_FB: read TIMEOUT done=%u xfer=%u left=%u\\n",\n'
    '\t\t\t\twb_done, xfer, len);\n'
    '\t\t\tfastboot_state = STATE_ERROR;\n'
    '\t\t\twb_fb_dump_logs();\n'
    '\t\t\treturn -1;\n'
    '\t\t}\n'
    '\t\tif (txn_status < 0) {\n'
    '\t\t\tdprintf(CRITICAL, "WB_FB: read txn FAIL status=%d done=%u\\n",\n'
    '\t\t\t\ttxn_status, wb_done);\n'
    '\t\t\tgoto oops;\n'
    '\t\t}\n'))

fb_transforms.append(('read_count',
    '\t\tcount += req->length;\n'
    '\t\tbuf += req->length;\n'
    '\t\tlen -= req->length;\n'
    '\n'
    '\t\t/* short transfer? */\n'
    '\t\tif (req->length != xfer) break;\n',
    '\t\tcount += req->length;\n'
    '\t\tbuf += req->length;\n'
    '\t\tlen -= req->length;\n'
    '\t\twb_done = count;\n'
    '\t\tif ((wb_done & 0xffff) == 0)\n'
    '\t\t\tdprintf(ALWAYS, "WB_FB: read CHUNK done=%u left=%u\\n", count, len);\n'
    '\n'
    '\t\t/* short transfer? */\n'
    '\t\tif (req->length != xfer) break;\n'))

fb_transforms.append(('read_oops',
    'oops:\n'
    '\tfastboot_state = STATE_ERROR;\n'
    '\treturn -1;\n'
    '}\n'
    '\n'
    'static int hsusb_usb_write(void *buf, unsigned len)\n',
    'oops:\n'
    '\tfastboot_state = STATE_ERROR;\n'
    '\tdprintf(CRITICAL, "WB_FB: read OOPS done=%u left=%u state=%u\\n",\n'
    '\t\twb_done, len, fastboot_state);\n'
    '\twb_fb_dump_logs();\n'
    '\treturn -1;\n'
    '}\n'
    '\n'
    'static int hsusb_usb_write(void *buf, unsigned len)\n'))

fb_transforms.append(('write_enter',
    'static int hsusb_usb_write(void *buf, unsigned len)\n'
    '{\n'
    '\tint r;\n',
    'static int hsusb_usb_write(void *buf, unsigned len)\n'
    '{\n'
    '\tint r;\n'
    '\tunsigned wb_done = 0;\n'
    '\tdprintf(ALWAYS, "WB_FB: write ENTER len=%u buf=%p state=%u\\n",\n'
    '\t\tlen, buf, fastboot_state);\n'))

fb_transforms.append(('write_loop',
    '\t\tr = udc_request_queue(in, req);\n'
    '\t\tif (r < 0) {\n'
    '\t\t\tdprintf(INFO, "usb_write() queue failed\\n");\n'
    '\t\t\tgoto oops;\n'
    '\t\t}\n'
    '\t\tevent_wait(&txn_done);\n'
    '\t\tif (txn_status < 0) {\n'
    '\t\t\tdprintf(INFO, "usb_write() transaction failed\\n");\n'
    '\t\t\tgoto oops;\n'
    '\t\t}\n',
    '\t\tr = udc_request_queue(in, req);\n'
    '\t\tif (r < 0) {\n'
    '\t\t\tdprintf(CRITICAL, "WB_FB: write queue FAIL r=%d done=%u\\n", r, wb_done);\n'
    '\t\t\tgoto oops;\n'
    '\t\t}\n'
    '\t\tif (event_wait_timeout(&txn_done, 3000) != 0) {\n'
    '\t\t\tdprintf(CRITICAL, "WB_FB: write TIMEOUT done=%u xfer=%u left=%u\\n",\n'
    '\t\t\t\twb_done, xfer, len);\n'
    '\t\t\tfastboot_state = STATE_ERROR;\n'
    '\t\t\twb_fb_dump_logs();\n'
    '\t\t\treturn -1;\n'
    '\t\t}\n'
    '\t\tif (txn_status < 0) {\n'
    '\t\t\tdprintf(CRITICAL, "WB_FB: write txn FAIL status=%d done=%u\\n",\n'
    '\t\t\t\ttxn_status, wb_done);\n'
    '\t\t\tgoto oops;\n'
    '\t\t}\n'))

fb_transforms.append(('write_count',
    '\t\tcount += req->length;\n'
    '\t\t_buf += req->length;\n'
    '\t\tlen -= req->length;\n'
    '\n'
    '\t\t/* short transfer? */\n'
    '\t\tif (req->length != xfer) break;\n',
    '\t\tcount += req->length;\n'
    '\t\t_buf += req->length;\n'
    '\t\tlen -= req->length;\n'
    '\t\twb_done = count;\n'
    '\t\tif ((wb_done & 0xffff) == 0)\n'
    '\t\t\tdprintf(ALWAYS, "WB_FB: write CHUNK done=%u left=%u\\n", count, len);\n'
    '\n'
    '\t\t/* short transfer? */\n'
    '\t\tif (req->length != xfer) break;\n'))

fb_transforms.append(('write_oops',
    'oops:\n'
    '\tfastboot_state = STATE_ERROR;\n'
    '\treturn -1;\n'
    '}\n'
    '\n'
    'void fastboot_ack(const char *code, const char *reason)\n',
    'oops:\n'
    '\tfastboot_state = STATE_ERROR;\n'
    '\tdprintf(CRITICAL, "WB_FB: write OOPS done=%u left=%u state=%u\\n",\n'
    '\t\twb_done, len, fastboot_state);\n'
    '\twb_fb_dump_logs();\n'
    '\treturn -1;\n'
    '}\n'
    '\n'
    'void fastboot_ack(const char *code, const char *reason)\n'))

fb_transforms.append(('ack',
    'void fastboot_ack(const char *code, const char *reason)\n'
    '{\n'
    '\tSTACKBUF_DMA_ALIGN(response, LARGE_RSP_SIZE);\n',
    'void fastboot_ack(const char *code, const char *reason)\n'
    '{\n'
    '\tSTACKBUF_DMA_ALIGN(response, LARGE_RSP_SIZE);\n'
    '\tdprintf(ALWAYS, "WB_FB: ack %s %s state=%u dl=%u\\n",\n'
    '\t\tcode, reason ? reason : "", fastboot_state, download_size);\n'))

fb_transforms.append(('download_enter',
    'static void cmd_download(const char *arg, void *data, unsigned sz)\n'
    '{\n'
    '\tSTACKBUF_DMA_ALIGN(response, MAX_RSP_SIZE);\n'
    '\tunsigned len = hex2unsigned(arg);\n'
    '\tint r;\n',
    'static void cmd_download(const char *arg, void *data, unsigned sz)\n'
    '{\n'
    '\tSTACKBUF_DMA_ALIGN(response, MAX_RSP_SIZE);\n'
    '\tunsigned len = hex2unsigned(arg);\n'
    '\tint r;\n'
    '\tdprintf(ALWAYS, "WB_FB: download ENTER len=%u max=%u base=%p\\n",\n'
    '\t\tlen, download_max, download_base);\n'))

fb_transforms.append(('download_flow',
    '\tsnprintf((char *)response, MAX_RSP_SIZE, "DATA%08x", len);\n'
    '\tif (usb_if.usb_write(response, strlen((const char *)response)) < 0)\n'
    '\t\treturn;\n'
    '\t/*\n'
    '\t * Discard the cache contents before starting the download\n'
    '\t */\n'
    '\tarch_invalidate_cache_range((addr_t) download_base, ROUNDUP(len, CACHE_LINE));\n'
    '\n'
    '\tr = usb_if.usb_read(download_base, len);\n'
    '\tif ((r < 0) || ((unsigned) r != len)) {\n'
    '\t\tfastboot_state = STATE_ERROR;\n'
    '\t\treturn;\n'
    '\t}\n'
    '\tdownload_size = len;\n'
    '\tfastboot_okay("");\n',
    '\tsnprintf((char *)response, MAX_RSP_SIZE, "DATA%08x", len);\n'
    '\tdprintf(ALWAYS, "WB_FB: download SEND-DATA %s\\n", response);\n'
    '\tif (usb_if.usb_write(response, strlen((const char *)response)) < 0) {\n'
    '\t\tdprintf(CRITICAL, "WB_FB: download DATA write failed\\n");\n'
    '\t\twb_fb_dump_logs();\n'
    '\t\treturn;\n'
    '\t}\n'
    '\tdprintf(ALWAYS, "WB_FB: download DATA sent, reading payload\\n");\n'
    '\t/*\n'
    '\t * Discard the cache contents before starting the download\n'
    '\t */\n'
    '\tarch_invalidate_cache_range((addr_t) download_base, ROUNDUP(len, CACHE_LINE));\n'
    '\n'
    '\tr = usb_if.usb_read(download_base, len);\n'
    '\tdprintf(ALWAYS, "WB_FB: download read ret=%d len=%u state=%u\\n",\n'
    '\t\tr, len, fastboot_state);\n'
    '\tif ((r < 0) || ((unsigned) r != len)) {\n'
    '\t\tfastboot_state = STATE_ERROR;\n'
    '\t\tdprintf(CRITICAL, "WB_FB: download FAIL r=%d len=%u\\n", r, len);\n'
    '\t\twb_fb_dump_logs();\n'
    '\t\treturn;\n'
    '\t}\n'
    '\tdownload_size = len;\n'
    '\tdprintf(ALWAYS, "WB_FB: download DONE len=%u\\n", len);\n'
    '\tfastboot_okay("");\n'))

fb_transforms.append(('loop_cmd',
    '\t\tdprintf(INFO,"fastboot: %s\\n", buffer);\n',
    '\t\tdprintf(INFO,"fastboot: %s\\n", buffer);\n'
    '\t\tdprintf(ALWAYS, "WB_FB: CMD %s state=%u dl=%u\\n",\n'
    '\t\t\t(const char *)buffer, fastboot_state, download_size);\n'))

patch(FB, fb_transforms, 'P-fb-diag-fastboot')

# ------------------------------------------------------------------- aboot.c
ab_transforms = [('wrapper',
    '/* WB_LOGDUMP end */\n',
    '/* WB_LOGDUMP end */\n\n'
    '/* WB_FB_DIAG: fastboot 卡死时把当前 LK 日志固化到 apanic 新槽 */\n'
    'void wb_fb_dump_logs(void)\n'
    '{\n'
    '\twb_logdump_flush();\n'
    '}\n')]
patch(AB, ab_transforms, 'P-fb-diag-aboot')

if fails:
    for f in fails:
        print('ERROR: ' + f)
    sys.exit(1)

print('lk_fastboot_diag_patch: ALL OK')

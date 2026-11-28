#!/usr/bin/env python3
"""给 lk2nd/lk1st 的 fastboot 收发路径加诊断日志（v4 = v3 纯日志 + 看门狗落盘）。

v4 新增：独立线程每 2s 把 DDR 日志环固化到 apanic 槽 159（magic 'WBWD'）。
  v3 的日志只在 DDR 环里，卡在 fastboot 不跳内核 -> logdump 不触发 -> 重启丢日志；
  且卡死后 fastboot 命令通道死，`oem log` 也读不到。看门狗在独立线程上下文写
  mmc（不在 USB 回调），不与 event_wait 状态机交互，卡死时最后一份日志留在 apanic，
  进 9008 用 edl.py r apanic 读出按 magic 搜 'WBWD' 即可看到崩溃现场。

v3 设计原则：**绝不改变同步逻辑，绝不在 USB 上下文做 mmc 写**。
  - txn_done 是 EVENT_FLAG_AUTOUNSIGNAL 事件；一旦 event_wait_timeout 超时返回，
    AUTOUNSIGNAL 的信号语义会错位，req_complete 后续 signal 残留，整个状态机崩坏。
    v1/v2 用 event_wait_timeout(3000) 导致连 getvar 都挂，已证实。
    => v3 完全保留原始 event_wait(&txn_done)。
  - v1/v2 在失败分支调 wb_fb_dump_logs()（内部 mmc_write 128KB），在 USB 收发
    上下文里做 mmc 写极危险，也是卡死诱因之一 => v3 全部去掉。
  - chunk 日志每 64KB 一条（7.7MB≈118 行），避免 UART 拖垮。

只在线程上下文打日志：cmd_download / fastboot_ack / 命令循环 /
hsusb_usb_read/write 的 ENTER 与失败分支。

用法: python3 lk_fastboot_diag_patch.py <lk2nd源码根目录>
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'lk2nd'
fails = []
TAG = 'WB_FB_DIAG4'


def patch(relpath, transforms, tag):
    p = os.path.join(root, relpath)
    if not os.path.exists(p):
        fails.append('%s: 文件不存在 %s' % (tag, relpath))
        return
    s = open(p).read()
    if TAG in s:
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

fb_transforms = []

fb_transforms.append(('marker',
    '#include "fastboot.h"\n',
    '#include "fastboot.h"\n\n'
    '#include <mmc.h>\n'
    '#include <partition_parser.h>\n'
    '#include <malloc.h>\n\n'
    '/* WB_FB_DIAG4: 纯日志 + 看门狗落盘，不改同步、不在 USB 回调做 mmc 写 */\n'))

# 注意：req_complete() 不打日志（回调上下文 dprintf 会死锁，v1 已证实）。
# 注意：event_wait(&txn_done) 原样保留，绝不改成 event_wait_timeout。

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
    '\t\tevent_wait(&txn_done);\n'
    '\n'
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
    '\t\tevent_wait(&txn_done);\n'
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

# ---- v4 看门狗：独立线程周期性把日志环固化到 apanic 槽 159 ----
WB_WATCHDOG = r'''
/* WB_WATCHDOG v4: 独立线程周期性把 DDR 日志环固化到 apanic 槽 159。
 * 不碰 USB 同步逻辑、不在 USB 回调上下文写 mmc。卡死后从 9008 读 apanic，
 * 按 magic 'WBWD' 定位槽 159 即最后一份崩溃现场日志。 */
extern unsigned int log_copy(void *dst);

#define WB_WD_SLOT     159
#define WB_WD_MAGIC    0x44574257  /* "WBWD" little-endian */

static int wb_watchdog_thread(void *arg)
{
	int idx;
	unsigned long long ptn, base;
	unsigned char *buf = NULL, *slot = NULL;
	unsigned len, csum, i;

	idx = partition_get_index("apanic");
	if (idx < 0)
		return -1;
	ptn = partition_get_offset(idx);
	if (!ptn)
		return -1;
	mmc_set_lun(partition_get_lun(idx));

	buf = memalign(CACHE_LINE, 65536);
	slot = memalign(CACHE_LINE, 65536);
	if (!buf || !slot)
		goto out;

	for (;;) {
		thread_sleep(2000);
		memset(buf, 0, 65536);
		len = log_copy(buf + 16);
		if (len < 4)
			continue;
		if (len > 65536 - 16)
			len = 65536 - 16;

		memset(slot, 0, 65536);
		*(unsigned int *)slot = WB_WD_MAGIC;
		*(unsigned int *)(slot + 4) = len;
		csum = 0;
		for (i = 0; i < len; i++)
			csum += buf[16 + i];
		*(unsigned int *)(slot + 8) = csum;
		memcpy(slot + 16, buf + 16, len);

		base = ptn + (unsigned long long)WB_WD_SLOT * 65536;
		mmc_write(base, 65536, slot);
	}
out:
	if (buf) free(buf);
	if (slot) free(slot);
	return 0;
}

'''

fb_transforms.append(('wd_func',
    'int fastboot_init(void *base, unsigned size)\n'
    '{\n',
    WB_WATCHDOG +
    'int fastboot_init(void *base, unsigned size)\n'
    '{\n'))

fb_transforms.append(('wd_start',
    '\tusb_if.udc_start();\n\n\treturn 0;\n',
    '\t/* WB_WATCHDOG v4: 启动日志固化看门狗（独立线程，不碰 USB 收发） */\n'
    '\tthr = thread_create("wb_watchdog", wb_watchdog_thread, 0,\n'
    '\t\tDEFAULT_PRIORITY, DEFAULT_STACK_SIZE);\n'
    '\tif (thr)\n'
    '\t\tthread_resume(thr);\n\n'
    '\tusb_if.udc_start();\n\n\treturn 0;\n'))

patch(FB, fb_transforms, 'P-fb-diag-v4')

if fails:
    for f in fails:
        print('ERROR: ' + f)
    sys.exit(1)

print('lk_fastboot_diag_patch: ALL OK')

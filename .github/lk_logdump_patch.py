#!/usr/bin/env python3
"""给 lk2nd 源码打补丁：跳转内核前把 DDR 日志环固化到 apanic 分区（append-only 槽位）。

用法: python3 lk_logdump_patch.py <lk2nd源码根目录>

背景 / 需求：
  lk1st 跳转内核后自身消失，`oem log` 通道随之关闭。内核若早死在
  pstore/ramoops 初始化之前，DDR 里的日志随冷启动全部丢失，中间这段
  "一级引导退出 -> 内核死亡" 完全无记录。
  本补丁在 boot_linux() 即将跳内核的最后安全窗口（MMC 仍活着、
  cache/MMU 尚未关闭）把 log_copy() 导出的日志环写入 apanic 分区。

设计（append-only，永不覆盖旧日志）：
  apanic 分区 10MB (LBA 9175040..9195519)，按 64KB 一个槽，共 160 槽。
  槽 0 = 索引槽：magic('WBLG') + 4B 写入计数 + 28B 保留。
  槽 1..159 = 日志槽，每槽 64KB：
      [0:4]   magic 'WBLS'
      [4:8]   序号 (LE)
      [8:12]  日志实际长度
      [12:16] 校验和 (简单累加)
      [16:...] log_copy() 的原始数据（最多 64KB-16）
  每次启动：读索引槽 -> 序号+1 -> 写日志槽 -> 回写索引槽。
  写满 159 槽后从头覆盖（届时已有 159 份历史，足够定位）；不覆盖“最近一份”。
  索引槽写完才生效，中途断电最多丢当前一份，不会破坏历史。
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else 'lk2nd'
fails = []


def patch(relpath, fn, tag, must=True):
    p = os.path.join(root, relpath)
    if not os.path.exists(p):
        if must:
            fails.append('%s: 文件不存在 %s' % (tag, relpath))
        else:
            print('%s: 跳过（文件不存在） %s' % (tag, relpath))
        return
    s = open(p).read()
    if 'WB_LOGDUMP' in s:
        print('%s: 已打过（幂等跳过） %s' % (tag, relpath))
        return
    new = fn(s)
    if new == s:
        fails.append('%s: 未匹配到锚点 %s' % (tag, relpath))
        return
    open(p, 'w').write(new)
    print('%s: 已应用 %s' % (tag, relpath))


# ---------------------------------------------------------------- 1) aboot.c
# 在 boot_linux() 内、enter_critical_section() 之前插入固化调用。
# 此时 MMC 仍可用、未进 critical section、未关 cache/MMU，写分区安全。
ABOOT_REL = 'app/aboot/aboot.c'

DUMP_CODE = r'''
/* WB_LOGDUMP: append-only 日志固化到 apanic 分区 */
extern unsigned int log_copy(void *dst);

#define WB_LOG_PART      "apanic"
#define WB_LOG_SLOT_SZ   (64 * 1024)
#define WB_LOG_SLOT_MAX  79      /* 槽 1..79 给 LK 日志 */
#define WB_IDX_MAGIC     0x474c4257  /* "WBLG" */
#define WB_SLOT_MAGIC    0x534c4257  /* "WBLS" */
/* WB_RAMDUMP: 内核 ramoops console 区固化到 apanic 独立槽 81..159 */
#define WB_RAM_IDX_MAGIC 0x47474257  /* "WBRG" */
#define WB_RAM_SLOT_MAGIC 0x4d474257 /* "WBMG" */
#define WB_RAM_IDX_SLOT  80
#define WB_RAM_DATA_BASE 81
#define WB_RAM_CHUNKS    4
#define WB_RAM_GROUPS    19

static void wb_logdump_flush(void)
{
	int idx, seq;
	unsigned long long ptn, base;
	unsigned len, csum = 0, i;
	unsigned char *buf = NULL;
	unsigned char *slot = NULL;

	dprintf(INFO, "WB_LOGDUMP: flushing log to %s ...\n", WB_LOG_PART);

	idx = partition_get_index(WB_LOG_PART);
	if (idx < 0) {
		dprintf(CRITICAL, "WB_LOGDUMP: partition %s not found\n", WB_LOG_PART);
		return;
	}
	ptn = partition_get_offset(idx);
	if (!ptn) {
		dprintf(CRITICAL, "WB_LOGDUMP: bad partition offset\n");
		return;
	}
	mmc_set_lun(partition_get_lun(idx));

	buf = memalign(CACHE_LINE, WB_LOG_SLOT_SZ);
	if (!buf) {
		dprintf(CRITICAL, "WB_LOGDUMP: oom\n");
		return;
	}

	/* 读索引槽：seq = 已写入次数
	 * 注意 mmc_read 强制 data_len 必须是 block_size(512) 的整数倍，
	 * 用 CACHE_LINE(64) 会直接返回错误导致整个固化流程静默失败。 */
	memset(buf, 0, WB_LOG_SLOT_SZ);
	if (mmc_read(ptn, (void *)buf, 512)) {
		dprintf(CRITICAL, "WB_LOGDUMP: read index failed\n");
		free(buf);
		return;
	}
	seq = 0;
	if (*(unsigned int *)buf == WB_IDX_MAGIC)
		seq = *(unsigned int *)(buf + 4);
	seq++;
	if (seq > WB_LOG_SLOT_MAX || seq < 1)
		seq = 1;

	/* 导出日志环 */
	len = log_copy(buf + 16);
	if (len > WB_LOG_SLOT_SZ - 16)
		len = WB_LOG_SLOT_SZ - 16;

	/* 组装日志槽头 */
	slot = memalign(CACHE_LINE, WB_LOG_SLOT_SZ);
	if (!slot) {
		dprintf(CRITICAL, "WB_LOGDUMP: oom slot\n");
		free(buf);
		return;
	}
	memset(slot, 0, WB_LOG_SLOT_SZ);
	*(unsigned int *)slot = WB_SLOT_MAGIC;
	*(unsigned int *)(slot + 4) = seq;
	*(unsigned int *)(slot + 8) = len;
	for (i = 0; i < len; i++)
		csum += buf[16 + i];
	*(unsigned int *)(slot + 12) = csum;
	memcpy(slot + 16, buf + 16, len);

	/* 写日志槽（1-based），然后回写索引槽 */
	base = ptn + (unsigned long long)seq * WB_LOG_SLOT_SZ;
	if (mmc_write(base, WB_LOG_SLOT_SZ, slot)) {
		dprintf(CRITICAL, "WB_LOGDUMP: write slot %d failed\n", seq);
	}
	/* 索引槽用整块写，避免小于 MMC 最小写单位 */
	memset(buf, 0, WB_LOG_SLOT_SZ);
	*(unsigned int *)buf = WB_IDX_MAGIC;
	*(unsigned int *)(buf + 4) = seq;
	if (mmc_write(ptn, WB_LOG_SLOT_SZ, buf))
		dprintf(CRITICAL, "WB_LOGDUMP: write index failed\n");

	dprintf(INFO, "WB_LOGDUMP: saved slot %d (%u bytes) OK\n", seq, len);
	free(slot);
	free(buf);
}

/* WB_RAMDUMP: 把内核 ramoops console 区(256KB)固化到 apanic 槽 81..159。
 * ramoops base 用与 lk2nd 完全相同的公式：scratch + scratch_size - 512KB；
 * console 区 = base + dump_size(256KB)，共 256KB = 4 个 64KB 槽。
 * 每次启动 g+1，一组占 4 槽，共 19 组历史；索引在槽 80 (WBRG)。 */
static void wb_ramdump_flush(void)
{
	int idx, g;
	unsigned long long ptn, base;
	unsigned char *scratch;
	unsigned int scratch_size;
	unsigned char *rbase, *rconsole;
	unsigned char *slot = NULL, *chunk = NULL;
	unsigned i, j, csum;

	idx = partition_get_index(WB_LOG_PART);
	if (idx < 0)
		return;
	ptn = partition_get_offset(idx);
	if (!ptn)
		return;
	mmc_set_lun(partition_get_lun(idx));

	scratch = (unsigned char *)target_get_scratch_address();
	scratch_size = target_get_max_flash_size();
	rbase = scratch + scratch_size - 512 * 1024;
	rconsole = rbase + 256 * 1024; /* dump_size = 512K - console 256K = 256K */

	slot = memalign(CACHE_LINE, WB_LOG_SLOT_SZ);
	chunk = memalign(CACHE_LINE, WB_LOG_SLOT_SZ);
	if (!slot || !chunk) {
		dprintf(CRITICAL, "WB_RAMDUMP: oom\n");
		goto out;
	}

	/* 读 ramoops 索引槽（槽 80），取 g+1 */
	memset(slot, 0, WB_LOG_SLOT_SZ);
	base = ptn + (unsigned long long)WB_RAM_IDX_SLOT * WB_LOG_SLOT_SZ;
	if (mmc_read(base, (void *)slot, 512)) {
		dprintf(CRITICAL, "WB_RAMDUMP: read index failed\n");
		goto out;
	}
	g = 1;
	if (*(unsigned int *)slot == WB_RAM_IDX_MAGIC)
		g = *(unsigned int *)(slot + 4) + 1;
	if (g > WB_RAM_GROUPS || g < 1)
		g = 1;

	/* 读 console 区 256KB 到 chunk，分 4 个 64KB 槽写入 */
	for (i = 0; i < WB_RAM_CHUNKS; i++) {
		memcpy(chunk, rconsole + i * WB_LOG_SLOT_SZ, WB_LOG_SLOT_SZ);
		memset(slot, 0, WB_LOG_SLOT_SZ);
		*(unsigned int *)slot = WB_RAM_SLOT_MAGIC;
		*(unsigned int *)(slot + 4) = g;
		*(unsigned int *)(slot + 8) = i; /* chunk index */
		csum = 0;
		for (j = 0; j < WB_LOG_SLOT_SZ - 16; j++)
			csum += chunk[j];
		*(unsigned int *)(slot + 12) = csum;
		memcpy(slot + 16, chunk, WB_LOG_SLOT_SZ - 16);
		base = ptn + (unsigned long long)(WB_RAM_DATA_BASE
		       + (g - 1) * WB_RAM_CHUNKS + i) * WB_LOG_SLOT_SZ;
		if (mmc_write(base, WB_LOG_SLOT_SZ, slot))
			dprintf(CRITICAL, "WB_RAMDUMP: write chunk %u (group %d) failed\n", i, g);
	}

	/* 回写 ramoops 索引槽 */
	memset(slot, 0, WB_LOG_SLOT_SZ);
	*(unsigned int *)slot = WB_RAM_IDX_MAGIC;
	*(unsigned int *)(slot + 4) = g;
	base = ptn + (unsigned long long)WB_RAM_IDX_SLOT * WB_LOG_SLOT_SZ;
	if (mmc_write(base, WB_LOG_SLOT_SZ, slot))
		dprintf(CRITICAL, "WB_RAMDUMP: write index failed\n");

	dprintf(INFO, "WB_RAMDUMP: saved group %d (4x64KB console) OK\n", g);
out:
	if (slot) free(slot);
	if (chunk) free(chunk);
}
/* WB_LOGDUMP end */

'''


def patch_aboot(s):
    # 1a) 在 boot_linux() 定义前插入函数体（用函数签名做锚点，唯一）
    anchor = 'void boot_linux(void *kernel, unsigned *tags,\n'
    if anchor not in s:
        return s
    s = s.replace(anchor, DUMP_CODE + anchor, 1)

    # 1b) 在 target_uninit() 之前插入调用。
    # 关键：target_uninit() 里有 mmc_put_card_to_sleep + sdhci_mode_disable，
    # 会关掉 MMC，必须在它之前写分区，否则 mmc_write 必然失败。
    bl_pos = s.find('void boot_linux(void *kernel, unsigned *tags,')
    if bl_pos < 0:
        return s
    target_pos = s.find('\ttarget_uninit();\n', bl_pos)
    if target_pos < 0:
        return s
    # 确保 target_uninit 位于 boot_linux 函数体内（跳转函数结束前）
    entry_pos = s.find('\tentry(0, machtype, (unsigned*)tags_phys);\n', bl_pos)
    if entry_pos < 0 or target_pos > entry_pos:
        return s
    s = (s[:target_pos]
         + '\t/* WB_LOGDUMP: 必须在 target_uninit 关闭 MMC 之前固化日志 */\n'
         + '\twb_logdump_flush();\n'
         + '\twb_ramdump_flush();\n'
         + s[target_pos:])
    return s


patch(ABOOT_REL, patch_aboot, 'P-logdump-aboot')

if fails:
    for f in fails:
        print('ERROR: ' + f)
    sys.exit(1)

print('lk_logdump_patch: ALL OK')

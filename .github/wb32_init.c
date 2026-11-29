/*
 * WB32 32-bit ARM crash initramfs /init
 *
 * 为什么要有这个文件：
 *   之前 CI 里 `cp /bin/busybox`，Ubuntu runner 是 x86_64，拷进去的是 x86-64 的
 *   busybox，32 位 ARM 内核根本无法 execve，导致 "No working init found" -> panic
 *   -> panic=5 循环重启。所以这里改成真 ARM 的 /init：本地用 NDK 交叉编译好，
 *   作为 .github/init_arm32 提交进仓库，CI 只负责 cp，完全不依赖 runner 工具链。
 *
 * 三条输出通道（按可靠性排序）：
 *   1. /probe.log  —— 写到 initramfs（ramfs）里的纯文本。内核侧的 wb32 kthread
 *      每 1.5s 把它读出来打包进 DDR 0x9f000400+，fastboot readl 直接可读。
 *      不依赖 /dev/mem、不依赖块设备、不依赖 pstore，是主通道。
 *   2. /dev/kmsg   —— 进内核 log buffer（ramoops 有 bit flip 污染，仅辅助）。
 *   3. /dev/tty0   —— 上屏，屏幕坏但能看见大概。
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <errno.h>
#include <dirent.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <sys/sysmacros.h>

static int g_kmsg = -1;
static int g_tty = -1;
static int g_log = -1;

static void out(const char *fmt, ...)
{
	char buf[1024];
	va_list ap;
	int n;

	va_start(ap, fmt);
	n = vsnprintf(buf, sizeof(buf) - 1, fmt, ap);
	va_end(ap);
	if (n <= 0)
		return;
	if (n > (int)sizeof(buf) - 2)
		n = (int)sizeof(buf) - 2;
	buf[n] = '\n';
	buf[n + 1] = '\0';

	if (g_log >= 0)
		(void)!write(g_log, buf, (size_t)n + 1);
	if (g_kmsg >= 0)
		(void)!write(g_kmsg, buf, (size_t)n + 1);
	if (g_tty >= 0) {
		(void)!write(g_tty, buf, (size_t)n);
		(void)!write(g_tty, "\r\n", 2);
	}
}

static void mkdir_p(const char *d)
{
	(void)mkdir(d, 0755);
}

static int dir_count(const char *path)
{
	DIR *dh = opendir(path);
	int n = 0;
	struct dirent *de;

	if (!dh)
		return -1;
	while ((de = readdir(dh)) != NULL) {
		if (de->d_name[0] == '.')
			continue;
		n++;
	}
	closedir(dh);
	return n;
}

/* 把一个目录的名字拼成一行（给分区表 / 设备节点用） */
static void list_dir(const char *tag, const char *path, int maxlen)
{
	DIR *dh = opendir(path);
	struct dirent *de;
	char line[900];
	int n;

	if (!dh) {
		out("%s %s: MISSING errno=%d", tag, path, errno);
		return;
	}
	n = snprintf(line, sizeof(line), "%s %s:", tag, path);
	while ((de = readdir(dh)) != NULL) {
		if (de->d_name[0] == '.')
			continue;
		if (n + (int)strlen(de->d_name) + 2 >= (int)sizeof(line) ||
		    n >= maxlen)
			break;
		n += snprintf(line + n, sizeof(line) - n, " %s", de->d_name);
	}
	closedir(dh);
	out("%s", line);
}

/* 把一个小文本文件整段打进日志（devices_deferred / partitions 等） */
static void dump_file(const char *tag, const char *path)
{
	char buf[1200];
	int fd = open(path, O_RDONLY);
	int n;

	if (fd < 0) {
		out("%s: open %s failed errno=%d", tag, path, errno);
		return;
	}
	n = (int)read(fd, buf, sizeof(buf) - 1);
	close(fd);
	if (n <= 0) {
		out("%s: %s empty/%d", tag, path, n);
		return;
	}
	buf[n] = '\0';
	out("%s: %s >>>", tag, path);
	{
		char *save = NULL;
		int k = 0;
		for (char *l = strtok_r(buf, "\n", &save); l; l = strtok_r(NULL, "\n", &save)) {
			if (++k > 24) {
				out("%s: ... (truncated)", tag);
				break;
			}
			out("%s| %s", tag, l);
		}
	}
}

int main(void)
{
	char buf[512];
	int fd;

	/* 1. 先把输出通道打开，任何一步崩了都留下痕迹 */
	mkdir_p("/proc");
	mkdir_p("/sys");
	mkdir_p("/dev");
	mkdir_p("/tmp");
	mkdir_p("/system");
	mkdir_p("/dev/block");
	mkdir_p("/sys/kernel/debug");

	(void)mount("proc", "/proc", "proc", 0, NULL);
	(void)mount("sysfs", "/sys", "sysfs", 0, NULL);
	(void)mount("devtmpfs", "/dev", "devtmpfs", 0, NULL);
	(void)mount("debugfs", "/sys/kernel/debug", "debugfs", 0, NULL);

	g_log = open("/probe.log", O_WRONLY | O_CREAT | O_TRUNC, 0644);
	g_kmsg = open("/dev/kmsg", O_WRONLY | O_NOCTTY);
	if (g_kmsg < 0) {
		(void)mknod("/dev/kmsg", S_IFCHR | 0600, makedev(1, 11));
		g_kmsg = open("/dev/kmsg", O_WRONLY | O_NOCTTY);
	}
	g_tty = open("/dev/tty0", O_WRONLY | O_NOCTTY);

	out("WB32INIT: ==== arm32 C init alive pid=%d ====", (int)getpid());
	out("WB32INIT: fds log=%d kmsg=%d tty=%d", g_log, g_kmsg, g_tty);

	fd = open("/proc/version", O_RDONLY);
	if (fd >= 0) {
		int n = (int)read(fd, buf, sizeof(buf) - 1);
		if (n > 0) {
			buf[n] = '\0';
			char *nl = strchr(buf, '\n');
			if (nl)
				*nl = '\0';
			out("WB32INIT: version: %s", buf);
		}
		close(fd);
	}
	fd = open("/proc/cmdline", O_RDONLY);
	if (fd >= 0) {
		int n = (int)read(fd, buf, sizeof(buf) - 1);
		if (n > 0) {
			buf[n] = '\0';
			char *nl = strchr(buf, '\n');
			if (nl)
				*nl = '\0';
			out("WB32INIT: cmdline: %s", buf);
		}
		close(fd);
	}

	/* 2. 设备节点 / 块设备情况：eMMC 到底有没有起来 */
	out("WB32INIT: /dev entries=%d", dir_count("/dev"));
	out("WB32INIT: /dev/block entries=%d", dir_count("/dev/block"));
	out("WB32INIT: mmcblk0 present=%d", access("/dev/mmcblk0", F_OK) == 0);
	out("WB32INIT: /sys/block entries=%d", dir_count("/sys/block"));
	list_dir("WB32INIT: sysblock", "/sys/block", 600);
	list_dir("WB32INIT: byname", "/dev/block/by-name", 700);
	list_dir("WB32INIT: devblock", "/dev/block", 700);
	dump_file("WB32INIT: partitions", "/proc/partitions");

	/* 3. 关键：deferred probe 里挂了哪些设备（eMMC -517 的等待对象就在这里） */
	dump_file("WB32INIT: deferred", "/sys/kernel/debug/devices_deferred");

	/* 4. 尝试挂 system（有块设备才有意义） */
	{
		const char *cands[] = {"/dev/block/by-name/system", "/dev/mmcblk0p22",
				       "/dev/mmcblk0p21", "/dev/mmcblk0p20", NULL};
		int mounted = 0;
		for (int i = 0; cands[i]; i++) {
			if (access(cands[i], F_OK) != 0) {
				out("WB32INIT: no %s", cands[i]);
				continue;
			}
			if (mount(cands[i], "/system", "ext4", MS_RDONLY, NULL) == 0) {
				out("WB32INIT: system mounted from %s", cands[i]);
				mounted = 1;
				break;
			}
			out("WB32INIT: mount %s failed errno=%d", cands[i], errno);
		}
		if (mounted) {
			dump_file("WB32INIT: buildprop", "/system/build.prop");
			out("WB32INIT: /system/bin/init exists=%d",
			    access("/system/bin/init", F_OK) == 0);
		}
	}

	out("WB32INIT: ==== probe done, parking (no panic) ====");
	if (g_log >= 0)
		(void)fsync(g_log);

	/* 5. 不 panic、不退出：把现场留在 RAM 里，别触发重启循环 */
	for (;;)
		(void)pause();
	return 0;
}

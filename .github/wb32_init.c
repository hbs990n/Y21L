/*
 * WB32 32-bit ARM crash initramfs /init
 *
 * 为什么要有这个文件：
 *   之前 CI 里 `cp /bin/busybox`，Ubuntu runner 是 x86_64，拷进去的是 x86-64 的
 *   busybox，32 位 ARM 内核根本无法 execve，导致 "No working init found" -> panic
 *   -> panic=5 循环重启。所以这里改成用交叉工具链静态编译一个真 ARM 的 /init，
 *   完全不依赖 busybox。
 *
 * 输出通道：
 *   /dev/kmsg -> 内核 console -> pstore/ramoops（LK 下 read_apanic.py 可读）
 *   同时写 /dev/tty0（framebuffer），方便直接看屏。
 *   DDR 0x9f000300+ 的 devmem 探针继续保留，但 /dev/mem 可能被 STRICT_DEVMEM 挡住，
 *   所以 kmsg 才是主通道。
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
#include <sys/mman.h>
#include <sys/wait.h>
#include <sys/sysmacros.h>

#define DDR_BASE 0x9f000300UL

static int g_kmsg = -1;
static int g_tty = -1;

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
	buf[n] = '\0';
	if (g_kmsg >= 0)
		(void)!write(g_kmsg, buf, (size_t)n);
	if (g_tty >= 0) {
		(void)!write(g_tty, buf, (size_t)n);
		(void)!write(g_tty, "\r\n", 2);
	}
}

/* 直接写物理地址（/dev/mem 被 STRICT_DEVMEM 挡住时会失败，只作辅助） */
static void ddr_write(unsigned long addr, unsigned int val)
{
	int fd = open("/dev/mem", O_RDWR | O_SYNC);
	unsigned long page = addr & ~0xfffUL;
	unsigned long off = addr & 0xfffUL;

	if (fd < 0)
		return;
	void *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, (off_t)page);
	if (p != MAP_FAILED) {
		*(volatile unsigned int *)((char *)p + off) = val;
		munmap(p, 4096);
	}
	close(fd);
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

int main(void)
{
	char buf[512];
	int fd;

	/* 1. 早期就把输出通道打开，保证任何一步崩了都有日志 */
	mkdir_p("/proc");
	mkdir_p("/sys");
	mkdir_p("/dev");
	mkdir_p("/tmp");
	mkdir_p("/system");
	mkdir_p("/dev/block");

	(void)mount("proc", "/proc", "proc", 0, NULL);
	(void)mount("sysfs", "/sys", "sysfs", 0, NULL);
	(void)mount("devtmpfs", "/dev", "devtmpfs", 0, NULL);

	g_kmsg = open("/dev/kmsg", O_WRONLY | O_NOCTTY);
	if (g_kmsg < 0) {
		(void)mknod("/dev/kmsg", S_IFCHR | 0600, makedev(1, 11));
		g_kmsg = open("/dev/kmsg", O_WRONLY | O_NOCTTY);
	}
	g_tty = open("/dev/tty0", O_WRONLY | O_NOCTTY);

	ddr_write(DDR_BASE, 0xb3000001u);

	out("WB32INIT: ==== arm32 init alive (pid=%d) ====", (int)getpid());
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
	ddr_write(DDR_BASE, 0xb3000002u);

	/* 2. 设备节点情况 */
	int nblk = dir_count("/dev");
	out("WB32INIT: /dev entries=%d", nblk);
	out("WB32INIT: mmcblk0 present=%d", access("/dev/mmcblk0", F_OK) == 0);
	out("WB32INIT: by-name entries=%d", dir_count("/dev/block/by-name"));
	ddr_write(DDR_BASE, 0xb3000003u | ((unsigned int)dir_count("/dev/block/by-name") & 0xff));

	/* 3. 列一下 by-name 里 system/boot/cache 的实际名字（关键：分区号到底是多少） */
	{
		DIR *dh = opendir("/dev/block/by-name");
		struct dirent *de;
		char line[600] = "WB32INIT: parts:";
		if (dh) {
			while ((de = readdir(dh)) != NULL) {
				if (de->d_name[0] == '.')
					continue;
				if (strlen(line) + strlen(de->d_name) + 2 >= sizeof(line))
					break;
				strcat(line, " ");
				strcat(line, de->d_name);
			}
			closedir(dh);
			out("%s", line);
		} else {
			out("WB32INIT: /dev/block/by-name missing (errno=%d)", errno);
		}
	}

	/* 4. 挂 system：先 by-name，再 p22 */
	const char *cands[] = {"/dev/block/by-name/system", "/dev/mmcblk0p22", "/dev/mmcblk0p21",
			       "/dev/mmcblk0p20", NULL};
	int mounted = 0;
	for (int i = 0; cands[i]; i++) {
		if (access(cands[i], F_OK) != 0)
			continue;
		if (mount(cands[i], "/system", "ext4", MS_RDONLY, NULL) == 0) {
			out("WB32INIT: system mounted from %s", cands[i]);
			mounted = 1;
			break;
		}
		out("WB32INIT: mount %s failed errno=%d", cands[i], errno);
	}
	ddr_write(DDR_BASE, mounted ? 0xb3000004u : 0xb3000084u);

	/* 5. 读 build.prop 头几行，确认是 Android 且版本对得上 */
	if (mounted) {
		fd = open("/system/build.prop", O_RDONLY);
		if (fd >= 0) {
			int n = (int)read(fd, buf, sizeof(buf) - 1);
			close(fd);
			if (n > 0) {
				buf[n] = '\0';
				char *save = NULL;
				int shown = 0;
				for (char *l = strtok_r(buf, "\n", &save); l && shown < 6;
				     l = strtok_r(NULL, "\n", &save)) {
					out("WB32INIT: prop: %s", l);
					shown++;
				}
			}
		} else {
			out("WB32INIT: /system/build.prop open failed errno=%d", errno);
		}
		out("WB32INIT: /system/bin/init exists=%d",
		    access("/system/bin/init", F_OK) == 0);
		out("WB32INIT: /system entries=%d", dir_count("/system"));
	}

	/* 6. 不 panic，也不退出：停在这里让现场留在 RAM 里 */
	out("WB32INIT: ==== probe done, parking (no panic) ====");
	ddr_write(DDR_BASE, 0xb30000ffu);
	for (;;)
		(void)pause();
	return 0;
}

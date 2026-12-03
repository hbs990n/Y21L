/*
 * WB64 debug init (v8, ARM64 port of init_shell.c)
 *
 * 与 32 位 init_shell.c 完全同构：给内核一个"活着的调试通道"——
 * USB CDC ACM 串口 + 内置微型 shell，不依赖 busybox / libc。
 *
 * v4 修复（2026-12-02）：shell 卡死根因 = PID1 单线程同步执行阻塞式命令。
 *   1) cat /proc/kmsg 是流式文件，读到缓冲末尾后 read() 阻塞等新日志，
 *      cat() 的 while(read>0) 永不退出 -> shell 永久卡死。
 *      修复：cat 用 O_NONBLOCK，读空返回 -EAGAIN 即退出（不丢已缓冲日志）。
 *   2) w /proc/wbctl x/scan 触发内核 i2c_transfer，NACK 总线上阻塞不返回，
 *      wfile() 卡死。修复：命令放进子进程，父进程 wait4(WNOHANG) 轮询+超时，
 *      超时放弃子进程（即使卡在内核 D 态 SIGKILL 无效也不拖死 shell）。
 *   3) 主循环每次回收僵尸子进程。
 *
 *   1) 挂 devtmpfs / proc / sysfs / devpts
 *   2) 把侦察信息写进 kmsg
 *   3) 等 /dev/ttyGS0 出现（g_serial gadget 绑定 UDC 后才有），
 *      最长 20 秒；一旦出现就 dup3 到 0/1/2，直接在串口上跑 shell
 *   4) 内置 shell：help ls cat w mnt sh exec pid reboot
 *   5) 如果 ttyGS0 一直不出现，写 kmsg 后 park（PID1 永不退出）
 *
 * ARM64 差异：
 *   - svc #0，syscall 号放 x8，参数 x0-x5（32 位是 r7 + r0-r4）
 *   - syscall 号用 asm-generic（aarch64），不是 ARM EABI
 *   - 没有 open/mkdir/mknod/dup2/pause，改用 openat/mkdirat/mknodat/dup3/nanosleep
 *   - fork 用 clone(SIGCHLD, 0)
 */
#define SYS_exit 93
#define SYS_exit_group 94
#define SYS_read 63
#define SYS_write 64
#define SYS_openat 56
#define SYS_close 57
#define SYS_execve 221
#define SYS_mknodat 33
#define SYS_mkdirat 34
#define SYS_getpid 172
#define SYS_mount 40
#define SYS_nanosleep 101
#define SYS_getdents64 61
#define SYS_dup3 24
#define SYS_reboot 142
#define SYS_wait4 260
#define SYS_clone 220
#define SYS_set_tid_address 96
#define SYS_kill 129
#define SYS_mmap 222
#define SYS_munmap 216

#define AT_FDCWD (-100L)
#define SIGCHLD 17
#define SIGKILL 9
#define WNOHANG 1
#define EAGAIN 11

#define O_RDONLY 0
#define O_WRONLY 1
#define O_RDWR 2
#define O_CREAT 0100
#define O_TRUNC 01000
#define O_NONBLOCK 04000

/* ---- v11: 串口 raw 模式（rx 收二进制必须，见 rx_recv 注释） ---- */
#define SYS_ioctl 29
#define TCGETS 0x5401
#define TCSETS 0x5402
#define TCFLSH 0x540B

/* asm-generic（arm64 用的就是这套，36 字节，无 ispeed/ospeed） */
struct ktermios {
	unsigned int c_iflag;
	unsigned int c_oflag;
	unsigned int c_cflag;
	unsigned int c_lflag;
	unsigned char c_line;
	unsigned char c_cc[19];
	unsigned char _pad[28];	/* 凑 64 字节，ioctl 多读几个字节无害 */
};

#define T_ICANON 0000002
#define T_ECHO   0000010
#define T_ECHOE  0000020
#define T_ECHOK  0000040
#define T_ECHONL 0000100
#define T_ISIG   0000001
#define T_IEXTEN 0100000
#define T_IXON   0002000
#define T_IXOFF  0010000
#define T_IXANY  0004000
#define T_ICRNL  0000400
#define T_INLCR  0000100
#define T_IGNCR  0000200
#define T_ISTRIP 0000040
#define T_BRKINT 0000002
#define T_INPCK  0000020
#define T_PARMRK 0000010
#define T_OPOST  0000001
#define T_VTIME  5	/* c_cc 下标 */
#define T_VMIN   6

/* ARM64: syscall number in x8, args in x0..x5 */
static long sc(long n, long a, long b, long c, long d, long e, long f)
{
	register long x8 __asm__("x8") = n;
	register long x0 __asm__("x0") = a;
	register long x1 __asm__("x1") = b;
	register long x2 __asm__("x2") = c;
	register long x3 __asm__("x3") = d;
	register long x4 __asm__("x4") = e;
	register long x5 __asm__("x5") = f;
	__asm__ volatile("svc #0" : "+r"(x0)
			 : "r"(x8), "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5)
			 : "memory");
	return x0;
}

static unsigned long slen(const char *s)
{
	unsigned long n = 0;
	while (s[n])
		n++;
	return n;
}

static int strcmp(const char *a, const char *b);
static void sleep_ms(long ms);

static long o_fd = 1;

static void wr(long fd, const char *s)
{
	if (s && *s)
		sc(SYS_write, fd, (long)s, (long)slen(s), 0, 0, 0);
}

static void put(const char *s)
{
	wr(o_fd > 0 ? o_fd : 1, s);
}

static void putd(long v)
{
	char b[24];
	int i = 0;
	unsigned long u;
	if (v < 0) {
		put("-");
		u = (unsigned long)(-v);
	} else {
		u = (unsigned long)v;
	}
	if (!u) {
		put("0");
		return;
	}
	while (u && i < 23) {
		b[i++] = '0' + (u % 10);
		u /= 10;
	}
	while (i--)
		sc(SYS_write, o_fd > 0 ? o_fd : 1, (long)&b[i], 1, 0, 0, 0);
}

static void nl(void)
{
	put("\r\n");
}

static long xopen(const char *p, long fl)
{
	return sc(SYS_openat, AT_FDCWD, (long)p, fl, 0644, 0, 0);
}

static void cat(const char *p)
{
	char b[256];
	/* v4: O_NONBLOCK —— /proc/kmsg 等流式文件读到缓冲末尾时
	 * read 返回 -EAGAIN(-11) 而不是永久阻塞等新数据；普通文件行为不变。
	 * 这样既拿到全部已缓冲日志，又不会占死 PID1 单线程 shell。 */
	long fd = xopen(p, O_RDONLY | O_NONBLOCK);
	long n;
	if (fd < 0) {
		put("cat: open failed ");
		putd(fd);
		nl();
		return;
	}
	while ((n = sc(SYS_read, fd, (long)b, sizeof(b), 0, 0, 0)) > 0)
		sc(SYS_write, o_fd > 0 ? o_fd : 1, (long)b, n, 0, 0, 0);
	if (n == -EAGAIN)
		put("[cat: stream drained]\r\n");
	sc(SYS_close, fd, 0, 0, 0, 0, 0);
}

/* v9: ev [ms] [eventN] —— 读 /dev/input/eventN（默认 event3），打印 input_event。
 * arm64 结构：timeval(2x8=16B) + type(u16) + code(u16) + value(s32) = 24B。
 * 只打印 EV_ABS / EV_KEY / 每个 SYN_REPORT 一行，方便核对触摸坐标范围。 */
static void ev(long ms, const char *node)
{
	char b[24 * 8];
	char path[40];
	const char *s;
	int k = 0;
	long fd, n, i, left = ms;
	path[k++] = '/'; path[k++] = 'd'; path[k++] = 'e'; path[k++] = 'v';
	path[k++] = '/'; path[k++] = 'i'; path[k++] = 'n'; path[k++] = 'p';
	path[k++] = 'u'; path[k++] = 't'; path[k++] = '/';
	for (s = node; *s && k < 38; s++)
		path[k++] = *s;
	path[k] = 0;

	fd = xopen(path, O_RDONLY | O_NONBLOCK);
	if (fd < 0) {
		put("ev: open failed ");
		putd(fd);
		put(" (");
		put(path);
		put(")");
		nl();
		return;
	}
	put("[ev: listening ");
	put(path);
	put(" ...]\r\n");
	while (left > 0) {
		int printed = 0;
		n = sc(SYS_read, fd, (long)b, sizeof(b), 0, 0, 0);
		if (n >= 24) {
			for (i = 0; i + 24 <= n; i += 24) {
				unsigned short t = *(unsigned short *)(b + i + 16);
				unsigned short c = *(unsigned short *)(b + i + 18);
				int v = *(int *)(b + i + 20);
				if (t == 3) {			/* EV_ABS */
					put(c == 53 ? "X=" : (c == 54 ? "Y=" : "ABS"));
					if (c != 53 && c != 54)
						putd(c);
					if (c != 53 && c != 54)
						put("=");
					putd(v);
					put(" ");
					printed = 1;
				} else if (t == 1) {		/* EV_KEY */
					put("KEY"); putd(c); put("="); putd(v); put(" ");
					printed = 1;
				} else if (t == 0 && printed) {	/* EV_SYN */
					nl();
					printed = 0;
				}
			}
		} else if (n == -EAGAIN) {
			sleep_ms(20);
			left -= 20;
		} else if (n < 0) {
			break;
		}
	}
	sc(SYS_close, fd, 0, 0, 0, 0, 0);
	put("[ev: done]\r\n");
}

struct dirent64 {
	unsigned long long d_ino;
	long long d_off;
	unsigned short d_reclen;
	unsigned char d_type;
	char d_name[];
};

static void ls(const char *p)
{
	char buf[1024];
	long fd = xopen(p, O_RDONLY);
	long n, off;
	if (fd < 0) {
		put("ls: open failed ");
		putd(fd);
		nl();
		return;
	}
	for (;;) {
		n = sc(SYS_getdents64, fd, (long)buf, sizeof(buf), 0, 0, 0);
		if (n <= 0)
			break;
		off = 0;
		while (off < n) {
			struct dirent64 *d = (struct dirent64 *)(buf + off);
			if (d->d_reclen < 20)
				break;
			put(d->d_type == 4 ? "  [d] " : "      ");
			put(d->d_name);
			put(d->d_type == 4 ? "/" : "");
			nl();
			off += d->d_reclen;
		}
	}
	sc(SYS_close, fd, 0, 0, 0, 0, 0);
}

static void wfile(const char *p, const char *v)
{
	long fd = xopen(p, O_WRONLY);
	if (fd < 0) {
		put("w: open failed ");
		putd(fd);
		put(" (");
		put(p);
		put(")");
		nl();
		return;
	}
	wr(fd, v);
	put("w: ok ");
	putd(slen(v));
	nl();
	sc(SYS_close, fd, 0, 0, 0, 0, 0);
}

static void sleep_ms(long ms)
{
	long ts[2];
	ts[0] = ms / 1000;
	ts[1] = (ms % 1000) * 1000000L;
	sc(SYS_nanosleep, (long)ts, 0, 0, 0, 0, 0);
}

/* v6: 物理地址写。/dev/mem + mmap 一页，写入 32-bit 值。
 * PROT_READ|PROT_WRITE=3, MAP_SHARED=1, fd=/dev/mem */
#define MAP_SHARED 1
#define PROT_RW 3
static long devmem_w(unsigned long phys, unsigned int val)
{
	long fd = sc(SYS_openat, AT_FDCWD, (long)"/dev/mem",
			O_RDWR, 0, 0, 0);
	long p;
	volatile unsigned int *v;
	if (fd < 0) {
		put("devmem: open /dev/mem failed ");
		putd(fd);
		nl();
		return fd;
	}
	p = sc(SYS_mmap, 0, 4096, PROT_RW, MAP_SHARED, fd,
		(long)(phys & ~0xfffUL));
	/* v7: 修复符号判断。mmap 成功返回用户态正地址（如 0x0000ffffb2576000），
	 * 旧写法 `p > -4096` 把任何正数都判成失败，SPMI 写入被整段跳过。
	 * 正确语义 = 内核 IS_ERR_VALUE: (unsigned long)p >= (unsigned long)-4095。
	 * 错误码落在 [-4095,-1]，即无符号下 >= -4095；合法地址远小于该值。 */
	if ((unsigned long)p >= (unsigned long)-4095UL) {
		put("devmem: mmap failed ");
		putd(p);
		nl();
		sc(SYS_close, fd, 0, 0, 0, 0, 0);
		return p;
	}
	v = (volatile unsigned int *)(p + (phys & 0xfff));
	*v = val;
	__asm__ volatile("dsb sy" ::: "memory");
	sc(SYS_munmap, p, 4096, 0, 0, 0, 0);
	sc(SYS_close, fd, 0, 0, 0, 0, 0);
	return 0;
}

/* v8: 物理地址读。与 devmem_w 对称，返回 32-bit 值（错误码为负）。
 * 用 PROT_READ|PROT_WRITE=3 / MAP_SHARED=1，O_RDWR 打开 /dev/mem。 */
static long devmem_r(unsigned long phys)
{
	long fd = sc(SYS_openat, AT_FDCWD, (long)"/dev/mem",
			O_RDWR, 0, 0, 0);
	long p;
	volatile unsigned int *v;
	unsigned int val;
	if (fd < 0) {
		put("devmem_r: open /dev/mem failed ");
		putd(fd);
		nl();
		return fd;
	}
	p = sc(SYS_mmap, 0, 4096, PROT_RW, MAP_SHARED, fd,
		(long)(phys & ~0xfffUL));
	if ((unsigned long)p >= (unsigned long)-4095UL) {
		put("devmem_r: mmap failed ");
		putd(p);
		nl();
		sc(SYS_close, fd, 0, 0, 0, 0, 0);
		return p;
	}
	v = (volatile unsigned int *)(p + (phys & 0xfff));
	val = *v;
	sc(SYS_munmap, p, 4096, 0, 0, 0, 0);
	sc(SYS_close, fd, 0, 0, 0, 0, 0);
	return (long)val;
}

/* v10: 往 /dev/fb0 填满纯色，用来验证 DRM -> MDP5 -> DSI -> 面板 整条链路。
 * 参数：color(RRGGBB hex) [w] [h]，默认 480x854，32bpp（DRM fbdev emulation）。
 * 这是标准系统通道：内核 DRM 驱动建好 fbdev，用户态只管画像素。 */
static void fb_fill(unsigned int color, long w, long h)
{
	long fd = xopen("/dev/fb0", O_RDWR);
	long p;
	unsigned long len = (unsigned long)w * (unsigned long)h * 4UL;
	volatile unsigned int *v;
	unsigned long i, n;
	if (fd < 0) {
		put("fb: open /dev/fb0 failed ");
		putd(fd);
		nl();
		return;
	}
	p = sc(SYS_mmap, 0, (long)len, PROT_RW, MAP_SHARED, fd, 0);
	if ((unsigned long)p >= (unsigned long)-4095UL) {
		put("fb: mmap failed ");
		putd(p);
		nl();
		sc(SYS_close, fd, 0, 0, 0, 0, 0);
		return;
	}
	v = (volatile unsigned int *)p;
	n = len / 4;
	for (i = 0; i < n; i++)
		v[i] = color;
	__asm__ volatile("dsb sy" ::: "memory");
	sc(SYS_munmap, p, (long)len, 0, 0, 0, 0);
	sc(SYS_close, fd, 0, 0, 0, 0, 0);
	put("fb: filled ");
	putd((long)w);
	put("x");
	putd(h);
	put(" color=");
	putd((long)color);
	nl();
}

/* v6: 用 SPMI Arbiter v2 写一个 PMIC 寄存器（PON APID=1）。
 * 写通道 CMD/CFG/STATUS/WDATA0 @ 0x2408000/+4/+8/+0x10
 * CMD = (opc<<27)|((reg&0xff)<<4)|bc ; opc=0 EXT_WRITEL */
static void pon_wreg(unsigned int off, unsigned int val)
{
	unsigned int cmd = ((off & 0xff) << 4); /* opc=0, bc=0 */
	devmem_w(0x2408010, val);              /* WDATA0 */
	devmem_w(0x2408000, cmd);              /* CMD: fire */
}

/* v6: reboot to LK/fastboot —— 不依赖内核 reboot-mode 驱动。
 * 直接写 PON_SOFT_RB_SPARE(0x88F)=0x08，再 WARM_RESET。
 * 序列与 tools/kreboot.sh 逐字一致（该项目已验证可靠）。 */
static void reboot_lk(void)
{
	put("lk: writing 0x88F=0x08 + WARM_RESET...\r\n");
	pon_wreg(0x8F, 0x08);        /* fastboot flag */
	sleep_ms(20);
	pon_wreg(0x5B, 0);           /* WARM_RESET: disarm */
	pon_wreg(0x5A, 0x1);         /* enable reset */
	pon_wreg(0x5B, 0x80);        /* trigger */
	devmem_w(0x004AB000, 0);     /* PS_HOLD -> 0 = warm reset now */
	put("lk: reset sequence sent\r\n");
}

/* v4: 可能阻塞的命令（cat 流式文件 / w 触发内核 i2c_transfer）放进子进程，
 * 父进程只用 WNOHANG 轮询，超时就放弃该子进程、主循环继续。
 * 关键：即使子进程卡在内核 D 态（i2c NACK，SIGKILL 都无效），
 *       父 shell 也不会被拖死——这是 shell 卡死的根治手段。 */
static const char *g_path;
static char g_val[160];

static void cat_thunk(void) { cat(g_path); }
static void wfile_thunk(void) { wfile(g_path, g_val); }

static void guarded(void (*fn)(void), long timeout_ms)
{
	long pid = sc(SYS_clone, SIGCHLD, 0, 0, 0, 0, 0);
	long st = 0;
	long i;
	if (pid == 0) {
		fn();                                /* 子进程：执行命令 */
		sc(SYS_exit, 0, 0, 0, 0, 0, 0);      /* 绝不返回主循环 */
	}
	if (pid < 0) {                           /* clone 失败：退化同步 */
		fn();
		return;
	}
	/* 父进程：非阻塞轮询，每 20ms 一次 */
	for (i = 0; i < timeout_ms / 20; i++) {
		long r = sc(SYS_wait4, pid, (long)&st, WNOHANG, 0, 0, 0);
		if (r == pid || r < 0)
			return;                          /* 正常结束 / 出错 */
		sleep_ms(20);
	}
	sc(SYS_kill, pid, SIGKILL, 0, 0, 0, 0);  /* 尽力而为，D 态无效也无妨 */
	sc(SYS_wait4, pid, (long)&st, WNOHANG, 0, 0, 0);
	put("[timeout: child abandoned, shell alive]\r\n");
}

/* 回收已结束的子进程，避免僵尸累积 */
static void reap(void)
{
	long st;
	while (sc(SYS_wait4, -1, (long)&st, WNOHANG, 0, 0, 0) > 0)
		;
}

static int run(const char *path, char **av)
{
	static char *envp[] = { "HOME=/", "TERM=linux",
				"PATH=/bin:/sbin:/usr/bin", 0 };
	/* ARM64 没有 fork 系统调用，用 clone(SIGCHLD, stack=0) 等价 fork */
	long pid = sc(SYS_clone, SIGCHLD, 0, 0, 0, 0, 0);
	long st = 0;
	if (pid == 0) {
		sc(SYS_execve, (long)path, (long)av, (long)envp, 0, 0, 0);
		wr(1, "exec failed: ");
		wr(1, path);
		wr(1, "\r\n");
		sc(SYS_exit, 127, 0, 0, 0, 0, 0);
	}
	sc(SYS_wait4, pid, (long)&st, 0, 0, 0, 0);
	return (int)((st >> 8) & 0xff);
}

static void recon(void)
{
	char *names[] = { "/sys/class/udc", "/sys/class/net",
			  "/sys/class/tty", "/dev", 0 };
	char *heads[] = { "WB64RECON udc:", "WB64RECON net:",
			  "WB64RECON tty:", "WB64RECON dev:", 0 };
	int i;
	char lbuf[512];
	long kfd = xopen("/dev/kmsg", O_WRONLY);
	if (kfd < 0)
		return;
	for (i = 0; names[i]; i++) {
		char buf[1024];
		long fd = xopen(names[i], O_RDONLY);
		int n = 0, off;
		long r;
		if (fd < 0) {
			wr(kfd, heads[i]);
			wr(kfd, " MISSING\r\n");
			continue;
		}
		for (;;) {
			r = sc(SYS_getdents64, fd, (long)buf, sizeof(buf), 0, 0, 0);
			if (r <= 0)
				break;
			off = 0;
			while (off < r && n < 380) {
				struct dirent64 *d =
					(struct dirent64 *)(buf + off);
				const char *s;
				if (d->d_reclen < 20)
					break;
				s = d->d_name;
				if (s[0] == '.' &&
				    (s[1] == 0 || (s[1] == '.' && s[2] == 0))) {
					off += d->d_reclen;
					continue;
				}
				while (*s && n < 380)
					lbuf[n++] = *s++;
				lbuf[n++] = ' ';
				off += d->d_reclen;
			}
		}
		sc(SYS_close, fd, 0, 0, 0, 0, 0);
		lbuf[n] = 0;
		wr(kfd, heads[i]);
		wr(kfd, " ");
		wr(kfd, lbuf);
		wr(kfd, "\r\n");
	}
	sc(SYS_close, kfd, 0, 0, 0, 0, 0);
}

static char line[256];
static char *av[16];

static int split(char *s, char **v, int max)
{
	int n = 0;
	while (*s) {
		while (*s == ' ' || *s == '\t')
			s++;
		if (!*s)
			break;
		if (n < max)
			v[n++] = s;
		while (*s && *s != ' ' && *s != '\t')
			s++;
		if (*s)
			*s++ = 0;
	}
	return n;
}

/* ---- v11: rx <path> <size> —— 串口二进制收文件（freestanding） ----
 * 协议（主机 ser_send.py <-> 设备 shell）：
 *   1) 主机发命令 "rx <path> <size>\n"，设备回 "R" (READY)
 *   2) 帧: 'W' 'B' seq(1B) len(1B) payload[len] xor(1B)
 *      xor = 前面所有字节(W,B,seq,len,payload...)逐字节异或
 *      len 范围 1..240；seq 从 0 递增，到 255 回绕
 *   3) 设备校验 OK -> 写文件, 回 'A' seq (ACK)
 *      校验错/序号错 -> 回 'N' seq (NAK)，主机重传该帧
 *   4) 收满 size 字节 -> 回 'D' (done)，关闭文件
 *
 * v11 修复（2026-12-03）——之前 rx 一定卡死，三个独立原因：
 *   a) 控制台 tty 处于 **canonical 模式**：read() 只在一整行（遇到换行）后才返回。
 *      二进制流里没有换行 -> 第 3 个字节就读不动，永久阻塞。这就是"卡死"根因。
 *   b) tty **IXON/IXOFF 开着**：payload 里出现 0x13(XOFF) 会直接把链路掐停。
 *   c) tty **ECHO 开着**：设备把收到的字节回显给主机，主机会把这些回显
 *      当成 ACK 解析，协议错乱。
 *   -> 进入 rx 前用 ioctl(TCGETS/TCSETS) 切 raw（关 ICANON/ECHO/ISIG/IEXTEN/
 *      IXON/IXOFF、关 OPOST、VMIN=0+VTIME=1），退出时原样恢复。
 *   -> VMIN=0/VTIME=1 让 read 最多等 100ms 就返回 0，超时语义才真正生效。
 *   -> 另外改成"按长度批量读"（rx_read_n），不再一字节一次 syscall。
 */
static long rx_read_n(long fd, unsigned char *out, long n, long timeout_ms)
{
	long got = 0, waited = 0;
	while (got < n && waited < timeout_ms) {
		long r = sc(SYS_read, fd, (long)(out + got), n - got, 0, 0, 0);
		if (r > 0) {
			got += r;
			waited = 0;
			continue;
		}
		waited += 100;	/* VTIME=1 -> 每次空读约 100ms */
	}
	return got;
}

static void rx_recv(const char *path, long total)
{
	long fd, got = 0;
	int seq = 0;
	unsigned char buf[244];
	unsigned char hdr[4];
	struct ktermios t;
	unsigned int s_iflag = 0, s_oflag = 0, s_lflag = 0;
	unsigned char s_vtime = 0, s_vmin = 0;
	int raw_ok = 0;

	/* 切 raw 模式（失败也继续，但会拿不到数据 -> 走超时退出） */
	if (sc(SYS_ioctl, 0, TCGETS, (long)&t, 0, 0, 0) == 0) {
		s_iflag = t.c_iflag;
		s_oflag = t.c_oflag;
		s_lflag = t.c_lflag;
		s_vtime = t.c_cc[T_VTIME];
		s_vmin = t.c_cc[T_VMIN];
		t.c_lflag &= ~(unsigned int)(T_ICANON | T_ECHO | T_ECHOE | T_ECHOK |
					     T_ECHONL | T_ISIG | T_IEXTEN);
		t.c_iflag &= ~(unsigned int)(T_IXON | T_IXOFF | T_IXANY | T_ICRNL |
					     T_INLCR | T_IGNCR | T_ISTRIP | T_BRKINT |
					     T_INPCK | T_PARMRK);
		t.c_oflag &= ~(unsigned int)T_OPOST;
		t.c_cc[T_VMIN] = 0;
		t.c_cc[T_VTIME] = 1;
		if (sc(SYS_ioctl, 0, TCSETS, (long)&t, 0, 0, 0) == 0) {
			raw_ok = 1;
			sc(SYS_ioctl, 0, TCFLSH, 0, 0, 0, 0);	/* 丢掉残留的输入 */
		} else {
			put("!raw\r\n");
		}
	} else {
		put("!tcgets\r\n");
	}

	fd = xopen(path, O_WRONLY | O_CREAT | O_TRUNC);
	if (fd < 0) {
		put("Eopen\r\n");
		goto restore;
	}
	put("R");		/* READY 握手 */
	while (got < total) {
		int c, len;
		unsigned char xr = 0, x;
		/* 同步帧头 'W' 'B'：15 秒总超时（不是每字节重置） */
		{
			long left = 15000;
			int synced = 0;
			while (left > 0 && !synced) {
				if (rx_read_n(0, hdr, 1, 500) < 1) { left -= 500; continue; }
				left -= 100;
				if (hdr[0] != 'W') continue;
				if (rx_read_n(0, hdr + 1, 1, 500) < 1) { left -= 500; continue; }
				left -= 100;
				if (hdr[1] == 'B') synced = 1;
			}
			if (!synced) goto timeout;
		}
		if (rx_read_n(0, hdr + 2, 2, 3000) < 2) goto timeout;	/* seq + len */
		len = hdr[3];
		if (len < 1 || len > 240) { put("N?"); continue; }
		/* 一次读满 payload[len] + xor(1) */
		if (rx_read_n(0, buf, (long)len + 1, 3000) < (long)len + 1) goto timeout;
		for (c = 0; c < 4; c++) xr ^= hdr[c];
		for (c = 0; c < len; c++) xr ^= buf[c];
		x = buf[len];
		if (x != xr || (int)hdr[2] != (seq & 0xFF)) {
			put("N"); sc(SYS_write, 1, (long)&hdr[2], 1, 0, 0, 0);	/* NAK */
			continue;
		}
		{
			long wrn = sc(SYS_write, fd, (long)buf, (long)len, 0, 0, 0);
			if (wrn != len) { put("Ewr\r\n"); goto out; }
		}
		got += len;
		put("A"); sc(SYS_write, 1, (long)&hdr[2], 1, 0, 0, 0);	/* ACK */
		seq++;
		if (seq > 255) seq = 0;
		continue;
timeout:
		put("T\r\n");
		goto out;
	}
	{
		char d = 'D';
		sc(SYS_write, 1, (long)&d, 1, 0, 0, 0);
		put("rx: done "); putd(got); nl();
	}
out:
	sc(SYS_close, fd, 0, 0, 0, 0, 0);
restore:
	if (raw_ok) {
		t.c_iflag = s_iflag;
		t.c_oflag = s_oflag;
		t.c_lflag = s_lflag;
		t.c_cc[T_VTIME] = s_vtime;
		t.c_cc[T_VMIN] = s_vmin;
		sc(SYS_ioctl, 0, TCSETS, (long)&t, 0, 0, 0);
	}
}

static void help(void)
{
	put("WB64 debug shell (freestanding, PID1)\r\n");
	put("  help                 this text\r\n");
	put("  ls [dir]             list dir (default /)\r\n");
	put("  cat <file>           dump file\r\n");
	put("  w <path> <value>     write value(+LF) to file (sysfs/procfs)\r\n");
	put("  mnt <src> <tgt> [fstype]   mount\r\n");
	put("  sh [args]            run /bin/busybox sh (if it works)\r\n");
	put("  exec <path> [args]   fork+exec any binary, wait result\r\n");
	put("  rx <path> <size>     receive binary file over serial (ser_send.py)\r\n");
	put("  pid                  show pid\r\n");
	put("  lk                   reboot to LK/fastboot (SPMI 0x88F + WARM_RESET)\r\n");
	put("  dw <phys> <val>      write 32-bit physical address (hex)\r\n");
	put("  dr <phys>            read 32-bit physical address (hex)\r\n");
	put("  ev [ms] [eventN]     dump input events (default 3000ms / event3)\r\n");
	put("  fb <RRGGBB> [w] [h]  fill /dev/fb0 with a solid color\r\n");
	put("  reboot [bootloader|recovery]  reboot (RESTART2 target -> LK/recovery)\r\n");
}

static void shell(void)
{
	put("\r\n=== WB64 debug shell ready ===\r\n");
	put("type 'help' for commands\r\n");
	for (;;) {
		int n = 0, cnt;
		char c;
		long r;
		put("# ");
		for (;;) {
			r = sc(SYS_read, 0, (long)&c, 1, 0, 0, 0);
			if (r <= 0) {
				sleep_ms(20);
				continue;
			}
			if (c == '\r' || c == '\n')
				break;
			if (c == 127 || c == 8) {
				if (n > 0)
					n--;
				continue;
			}
			if (n < 250)
				line[n++] = c;
		}
		line[n] = 0;
		nl();
		cnt = split(line, av, 16);
		if (cnt == 0)
			continue;
		reap();
		if (!strcmp(av[0], "help")) {
			help();
		} else if (!strcmp(av[0], "ls")) {
			ls(cnt > 1 ? av[1] : "/");
		} else if (!strcmp(av[0], "cat")) {
			if (cnt < 2)
				put("usage: cat <file>\r\n");
			else {
				/* v4: 放进子进程 + 3s 超时。正常文件立刻结束；
				 * 流式文件（kmsg）靠 O_NONBLOCK 秒退；
				 * 万一是会阻塞的怪文件，3s 后放弃、shell 继续。 */
				g_path = av[1];
				guarded(cat_thunk, 3000);
			}
		} else if (!strcmp(av[0], "w")) {
			int i, k = 0;
			if (cnt < 3) {
				put("usage: w <path> <value>\r\n");
				continue;
			}
			for (i = 2; i < cnt; i++) {
				const char *s = av[i];
				if (i > 2 && k < 158)
					g_val[k++] = ' ';
				while (*s && k < 158)
					g_val[k++] = *s++;
			}
			g_val[k++] = '\n';
			g_val[k] = 0;
			g_path = av[1];
			/* v4: wbctl x/scan 会在内核 i2c NACK 上阻塞，
			 * 5s 超时放弃；shell 不再被拖死。 */
			guarded(wfile_thunk, 5000);
		} else if (!strcmp(av[0], "mnt")) {
			long r2;
			if (cnt < 3) {
				put("usage: mnt <src> <tgt> [fstype]\r\n");
			} else {
				r2 = sc(SYS_mount, (long)av[1], (long)av[2],
					(long)(cnt > 3 ? av[3] : ""), 0, 0, 0);
				put(r2 < 0 ? "mount failed " : "mount ok ");
				putd(r2);
				nl();
			}
		} else if (!strcmp(av[0], "sh")) {
			char *a[4];
			a[0] = "sh";
			a[1] = "-i";
			a[2] = 0;
			put("[forking busybox sh]\r\n");
			putd(run("/bin/busybox", a));
			put(" <- sh exit\r\n");
		} else if (!strcmp(av[0], "exec")) {
			if (cnt < 2) {
				put("usage: exec <path> [args]\r\n");
			} else {
				av[cnt] = 0;
				putd(run(av[1], &av[1]));
				put(" <- exit\r\n");
			}
		} else if (!strcmp(av[0], "rx")) {
			if (cnt < 3) {
				put("usage: rx <path> <size>\r\n");
			} else {
				long sz = 0, j;
				for (j = 0; av[2][j]; j++)
					sz = sz * 10 + (av[2][j] - '0');
				rx_recv(av[1], sz);
			}
		} else if (!strcmp(av[0], "pid")) {
			putd(sc(SYS_getpid, 0, 0, 0, 0, 0, 0));
			nl();
		} else if (!strcmp(av[0], "lk")) {
			/* v6: 直接 SPMI 写 0x88F + WARM_RESET 进 LK/fastboot */
			reboot_lk();
		} else if (!strcmp(av[0], "dw")) {
			/* v6: dw <phys_hex> <val_hex> —— 单物理地址 32-bit 写 */
			unsigned long pa = 0;
			unsigned int vv = 0;
			int h;
			if (cnt < 3) {
				put("usage: dw <phys> <val> (hex)\r\n");
			} else {
				for (h = 0; av[1][h]; h++) {
					unsigned char cc = av[1][h];
					unsigned int d;
					if (cc >= '0' && cc <= '9') d = cc - '0';
					else if (cc >= 'a' && cc <= 'f') d = cc - 'a' + 10;
					else if (cc >= 'A' && cc <= 'F') d = cc - 'A' + 10;
					else break;
					pa = (pa << 4) | d;
				}
				for (h = 0; av[2][h]; h++) {
					unsigned char cc = av[2][h];
					unsigned int d;
					if (cc >= '0' && cc <= '9') d = cc - '0';
					else if (cc >= 'a' && cc <= 'f') d = cc - 'a' + 10;
					else if (cc >= 'A' && cc <= 'F') d = cc - 'A' + 10;
					else break;
					vv = (vv << 4) | d;
				}
				putd(devmem_w(pa, vv));
				nl();
			}
		} else if (!strcmp(av[0], "dr")) {
			/* v8: dr <phys_hex> —— 单物理地址 32-bit 读 */
			unsigned long pa = 0;
			int h;
			if (cnt < 2) {
				put("usage: dr <phys> (hex)\r\n");
			} else {
				for (h = 0; av[1][h]; h++) {
					unsigned char cc = av[1][h];
					unsigned int d;
					if (cc >= '0' && cc <= '9') d = cc - '0';
					else if (cc >= 'a' && cc <= 'f') d = cc - 'a' + 10;
					else if (cc >= 'A' && cc <= 'F') d = cc - 'A' + 10;
					else break;
					pa = (pa << 4) | d;
				}
				putd(devmem_r(pa));
				nl();
			}
		} else if (!strcmp(av[0], "fb")) {
			/* v10: fb <RRGGBB hex> [w] [h] —— 整屏填纯色 */
			unsigned int col = 0;
			long w = 480, h = 854;
			int q;
			if (cnt < 2) {
				put("usage: fb <RRGGBB hex> [w] [h]\r\n");
			} else {
				for (q = 0; av[1][q]; q++) {
					unsigned char cc = av[1][q];
					unsigned int d;
					if (cc >= '0' && cc <= '9') d = cc - '0';
					else if (cc >= 'a' && cc <= 'f') d = cc - 'a' + 10;
					else if (cc >= 'A' && cc <= 'F') d = cc - 'A' + 10;
					else break;
					col = (col << 4) | d;
				}
				if (cnt > 2) {
					long t2 = 0;
					for (q = 0; av[2][q] >= '0' && av[2][q] <= '9'; q++)
						t2 = t2 * 10 + (av[2][q] - '0');
					if (t2 > 0)
						w = t2;
				}
				if (cnt > 3) {
					long t3 = 0;
					for (q = 0; av[3][q] >= '0' && av[3][q] <= '9'; q++)
						t3 = t3 * 10 + (av[3][q] - '0');
					if (t3 > 0)
						h = t3;
				}
				fb_fill(col, w, h);
			}
		} else if (!strcmp(av[0], "ev")) {
			/* v9: ev [ms] [eventN] —— 抓输入事件（默认 3000ms / event3） */
			long ms2 = 3000;
			const char *nd = "event3";
			if (cnt > 1) {
				long m2 = 0;
				int h;
				for (h = 0; av[1][h] >= '0' && av[1][h] <= '9'; h++)
					m2 = m2 * 10 + (av[1][h] - '0');
				if (m2 > 0)
					ms2 = m2;
			}
			if (cnt > 2)
				nd = av[2];
			ev(ms2, nd);
		} else if (!strcmp(av[0], "reboot")) {
			/* v5: 支持 RESTART2 + mode target。
			 * 无参数 = 普通 RESTART(0x1234567) 回系统（原行为）。
			 * reboot bootloader -> RESTART2(0x85237620)+"bootloader"，
			 *   触发 qcom_pon_reboot_mode_write 写 PMIC 0x88F=0x08 -> 进 LK/fastboot。
			 * reboot recovery    -> 同理 target "recovery" -> 0x88F=0x04。 */
			static const char target_bootloader[] = "bootloader";
			static const char target_recovery[] = "recovery";
			long target = 0;
			if (cnt >= 2 && !strcmp(av[1], "bootloader"))
				target = (long)target_bootloader;
			else if (cnt >= 2 && !strcmp(av[1], "recovery"))
				target = (long)target_recovery;
			put("rebooting...\r\n");
			if (target)
				sc(SYS_reboot, 0xfee1dead, 672274793, 0x85237620, target, 0, 0);
			else
				sc(SYS_reboot, 0xfee1dead, 672274793, 0x1234567, 0, 0, 0);
		} else {
			put(av[0]);
			put(": not found (try help)\r\n");
		}
	}
}

static int strcmp(const char *a, const char *b)
{
	while (*a && *a == *b) {
		a++;
		b++;
	}
	return (unsigned char)*a - (unsigned char)*b;
}

void _start(void)
{
	long t;
	int i;

	sc(SYS_mkdirat, AT_FDCWD, (long)"/dev", 0755, 0, 0, 0);
	sc(SYS_mkdirat, AT_FDCWD, (long)"/proc", 0755, 0, 0, 0);
	sc(SYS_mkdirat, AT_FDCWD, (long)"/sys", 0755, 0, 0, 0);
	sc(SYS_mkdirat, AT_FDCWD, (long)"/tmp", 0777, 0, 0, 0);
	sc(SYS_mkdirat, AT_FDCWD, (long)"/dev/pts", 0755, 0, 0, 0);

	sc(SYS_mount, (long)"devtmpfs", (long)"/dev", (long)"devtmpfs", 0, 0, 0);
	sc(SYS_mount, (long)"proc", (long)"/proc", (long)"proc", 0, 0, 0);
	sc(SYS_mount, (long)"sysfs", (long)"/sys", (long)"sysfs", 0, 0, 0);
	sc(SYS_mount, (long)"devpts", (long)"/dev/pts", (long)"devpts", 0, 0, 0);
	sc(SYS_mknodat, AT_FDCWD, (long)"/dev/kmsg", 0020644, 0x010b, 0, 0);

	{
		long k = xopen("/dev/kmsg", O_WRONLY);
		if (k >= 0) {
			wr(k, "WB64INIT: v10 nonblock+guard+lpmic+dr+ev+fb entered, waiting for ttyGS0\r\n");
			sc(SYS_close, k, 0, 0, 0, 0, 0);
		}
	}

	recon();

	/* 等 gadget 绑定 UDC 后出现的 /dev/ttyGS0（最长 20s） */
	for (i = 0; i < 200; i++) {
		t = xopen("/dev/ttyGS0", O_RDWR);
		if (t >= 0) {
			/* ARM64 用 dup3(old,new,flags=0)，等价于 dup2 */
			sc(SYS_dup3, t, 0, 0, 0, 0, 0);
			sc(SYS_dup3, t, 1, 0, 0, 0, 0);
			sc(SYS_dup3, t, 2, 0, 0, 0, 0);
			if (t > 2)
				sc(SYS_close, t, 0, 0, 0, 0, 0);
			o_fd = 1;
			{
				long k = xopen("/dev/kmsg", O_WRONLY);
				if (k >= 0) {
					wr(k, "WB64INIT: ttyGS0 up, shell ready\r\n");
					sc(SYS_close, k, 0, 0, 0, 0, 0);
				}
			}
			shell();
			break;
		}
		sleep_ms(100);
	}

	{
		long k = xopen("/dev/kmsg", O_WRONLY);
		if (k >= 0) {
			wr(k, "WB64INIT: ttyGS0 never appeared, parking\r\n");
			sc(SYS_close, k, 0, 0, 0, 0, 0);
		}
	}
	for (;;)
		sleep_ms(1000);
}

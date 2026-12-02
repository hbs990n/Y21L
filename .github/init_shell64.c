/*
 * WB64 debug init (v4, ARM64 port of init_shell.c)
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

#define AT_FDCWD (-100L)
#define SIGCHLD 17
#define SIGKILL 9
#define WNOHANG 1
#define EAGAIN 11

#define O_RDONLY 0
#define O_WRONLY 1
#define O_RDWR 2
#define O_CREAT 0100
#define O_NONBLOCK 04000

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
	put("  pid                  show pid\r\n");
	put("  reboot               reboot the board\r\n");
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
		} else if (!strcmp(av[0], "pid")) {
			putd(sc(SYS_getpid, 0, 0, 0, 0, 0, 0));
			nl();
		} else if (!strcmp(av[0], "reboot")) {
			put("rebooting...\r\n");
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
			wr(k, "WB64INIT: v4 nonblock+guard entered, waiting for ttyGS0\r\n");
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

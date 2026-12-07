// System V shared memory for kernels without CONFIG_SYSVIPC (the Pixel's Android kernel).
// LD_PRELOAD'ed into phone services that need it (sysv_shm = true), e.g. PostgreSQL, which
// creates a small SysV segment as an interlock next to its mmap'ed shared memory.
//
// A segment is a file /dev/shm/.sysvshm-<id> (the container's private tmpfs); id = key, or a
// fresh id for IPC_PRIVATE. Mappings are MAP_SHARED, so processes sharing a segment see the
// same memory. shm_nattch is always reported as 0: the kernel can't count attaches here.
// PostgreSQL's real protection against a second postmaster on the same data directory,
// postmaster.pid, is unaffected.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ipc.h>
#include <sys/mman.h>
#include <sys/shm.h>
#include <time.h>
#include <unistd.h>

#define MAX_MAPS 64
static struct { void *addr; size_t size; } maps[MAX_MAPS];

static void path_for(int id, char *buf, size_t len) {
    snprintf(buf, len, "/dev/shm/.sysvshm-%d", id);
}

static off_t file_size(int fd) {
    off_t size = lseek(fd, 0, SEEK_END);
    lseek(fd, 0, SEEK_SET);
    return size;
}

int shmget(key_t key, size_t size, int flags) {
    char path[64];
    int id, oflags = O_RDWR | O_CLOEXEC, fd;
    if (key == IPC_PRIVATE) {
        id = 0x40000000 | ((getpid() & 0x3fff) << 16) | (int)(time(NULL) & 0xffff);
        flags |= IPC_CREAT | IPC_EXCL;
    } else {
        id = (int)((uint32_t)key & 0x3fffffff);
    }
    if (flags & IPC_CREAT) oflags |= O_CREAT;
    if (flags & IPC_EXCL) oflags |= O_EXCL;
    path_for(id, path, sizeof path);
    fd = open(path, oflags, flags & 0777);
    if (fd < 0) return -1;               /* errno: ENOENT / EEXIST as for shmget */
    off_t have = file_size(fd);
    if (have == 0 && size > 0) {
        if (ftruncate(fd, (off_t)size) < 0) { close(fd); return -1; }
    } else if ((off_t)size > have) {
        close(fd); errno = EINVAL; return -1;
    }
    close(fd);
    return id;
}

void *shmat(int id, const void *addr, int flags) {
    char path[64];
    path_for(id, path, sizeof path);
    int fd = open(path, ((flags & SHM_RDONLY) ? O_RDONLY : O_RDWR) | O_CLOEXEC);
    if (fd < 0) { errno = EINVAL; return (void *)-1; }
    size_t size = (size_t)file_size(fd);
    void *at = mmap((void *)addr, size, PROT_READ | ((flags & SHM_RDONLY) ? 0 : PROT_WRITE),
                    MAP_SHARED | (addr ? MAP_FIXED : 0), fd, 0);
    close(fd);
    if (at == MAP_FAILED) return (void *)-1;
    for (int i = 0; i < MAX_MAPS; i++)
        if (!maps[i].addr) { maps[i].addr = at; maps[i].size = size; break; }
    return at;
}

int shmdt(const void *addr) {
    for (int i = 0; i < MAX_MAPS; i++)
        if (maps[i].addr == addr) {
            int rc = munmap(maps[i].addr, maps[i].size);
            maps[i].addr = NULL;
            return rc;
        }
    errno = EINVAL;
    return -1;
}

int shmctl(int id, int cmd, struct shmid_ds *buf) {
    char path[64];
    path_for(id, path, sizeof path);
    switch (cmd) {
    case IPC_RMID:
        return unlink(path) < 0 && errno != ENOENT ? -1 : 0;
    case IPC_STAT: {
        int fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) { errno = EINVAL; return -1; }
        memset(buf, 0, sizeof *buf);
        buf->shm_segsz = (size_t)file_size(fd);
        close(fd);
        buf->shm_perm.uid = buf->shm_perm.cuid = geteuid();
        buf->shm_perm.gid = buf->shm_perm.cgid = getegid();
        buf->shm_perm.mode = 0600;
        buf->shm_nattch = 0;
        return 0;
    }
    case IPC_SET:
        return 0;
    default:
        errno = EINVAL;
        return -1;
    }
}

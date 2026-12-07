# libsysvshm

SysV shared memory (shmget/shmat/shmdt/shmctl) on top of `/dev/shm` files, for services on Android
kernels built without `CONFIG_SYSVIPC` (PostgreSQL needs it). A service opts in with
`sysv_shm = true`; the agent mounts the library and sets `LD_PRELOAD`. `domain host setup` installs
it to the runtime's `/usr/local/lib/domains/`.

Rebuild for aarch64 (glibc 2.17 baseline symbols only) with any cross compiler, e.g.:

    aarch64-linux-gnu-gcc -shared -fPIC -O2 -Wall -Wextra -nostartfiles -o libsysvshm.so sysvshm.c

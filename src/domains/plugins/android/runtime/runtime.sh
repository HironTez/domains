#!/system/bin/sh
# Phone-side launcher for the domain services runtime. Runs as root on Android (magisk domain).
#
#   runtime.sh install TARBALL        unpack the Alpine rootfs (then: enter domains-runtime install)
#   runtime.sh boot                   mount every domain, start its network and services
#   runtime.sh domain D [UID [GiB]]   create (needs UID) or mount domain D's ext4 image (default 32 GiB)
#   runtime.sh enter [CMD...]         run CMD (default: a login shell) inside the runtime
#   runtime.sh down                   stop all domain containers and release the runtime
#
# The runtime is a mount namespace whose root is the Alpine rootfs (pivot_root, Android's tree
# detached), so it behaves like an ordinary Linux host: Podman can pivot_root and `podman exec`
# lands inside the container. Nothing mounted there is visible to Android, and nothing can
# propagate back: Android's / and /data are shared mounts, and a mount or unmount made under
# them from Android's namespace would reach Android itself.
#
# Layout (Android side): /data/domains/.runtime/rootfs   Alpine with podman/crun/conmon/slirp4netns
#                        /data/domains/.runtime/mntns    pins the runtime namespace
#                        /data/domains/images/<d>.img    domain storage (ext4), /domains/<d> inside
# Inside the runtime: /usr/local/sbin/domains-runtime does the work (see there).
set -e
R=/data/domains/.runtime
FS=$R/rootfs
IMAGES=/data/domains/images
MNTNS=$R/mntns
BB=/data/adb/magisk/busybox
PATHIN=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# Android's toybox mount turns some bind mounts into loop setups; use busybox throughout.
mount() { $BB mount "$@"; }
umount() { $BB umount "$@"; }

pinned() { grep -q " $MNTNS " /proc/mounts; }

# Runs in the new namespace (Android's root still visible): build the runtime's root and pivot.
ns_init() {
  mount --make-rprivate /
  mount -o bind $FS $FS
  mount -t proc proc $FS/proc
  mount -t sysfs -o nosuid,nodev,noexec sysfs $FS/sys
  mount -t cgroup2 -o nosuid,nodev,noexec cgroup2 $FS/sys/fs/cgroup
  # A minimal /dev: Android's own devices (binder, sensors, block devices...) stay invisible.
  mount -t tmpfs -o mode=755,nosuid tmpfs $FS/dev
  for n in null zero full random urandom tty fuse net/tun loop-control; do
    case $n in */*) mkdir -p $FS/dev/${n%/*} ;; esac
    touch $FS/dev/$n; mount -o bind /dev/$n $FS/dev/$n
  done
  mkdir -p $FS/dev/pts $FS/dev/shm $FS/dev/mqueue
  mount -t devpts -o newinstance,ptmxmode=0666,mode=620 devpts $FS/dev/pts
  ln -sf pts/ptmx $FS/dev/ptmx
  mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs $FS/dev/shm
  ln -sf /proc/self/fd $FS/dev/fd
  ln -sf /proc/self/fd/0 $FS/dev/stdin; ln -sf /proc/self/fd/1 $FS/dev/stdout; ln -sf /proc/self/fd/2 $FS/dev/stderr
  mount -t tmpfs -o mode=755,nosuid,nodev tmpfs $FS/run
  mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs $FS/tmp
  mkdir -p $IMAGES $FS/images $FS/domains
  mount -o bind $IMAGES $FS/images
  mkdir -p $FS/.android
  cd $FS
  $BB pivot_root . .android
  cd /
  # After the pivot, Android's tree (and busybox in it) is only reachable under /.android.
  /.android$BB umount -l /.android
}

case "${1:-}" in
  _ns_init) ns_init; exit 0 ;;
  install)  # unpack only; packages: runtime.sh enter domains-runtime install
    mkdir -p $FS $IMAGES; chmod 711 /data/domains; chmod 700 $R $IMAGES
    [ -x $FS/bin/busybox ] || $BB tar -xzf "$2" -C $FS
    printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' > $FS/etc/resolv.conf
    exit 0 ;;
  down)
    pinned || exit 0
    $BB nsenter --mount=$MNTNS -- /usr/bin/env -i PATH=$PATHIN /bin/sh /usr/local/sbin/domains-runtime down || true
    umount $MNTNS && echo "runtime released"
    exit 0 ;;
esac

[ -x $FS/bin/busybox ] || { echo "runtime not installed" >&2; exit 1; }
if ! pinned; then
  # The pin itself sits under a private bind of $R so it doesn't propagate into Android.
  grep -q " $R " /proc/mounts || mount -o bind $R $R
  mount --make-private $R
  touch $MNTNS
  $BB unshare --mount=$MNTNS --propagation private /system/bin/sh "$0" _ns_init
fi
# A new domain image is created here (sparse, labelled) and formatted inside as <d>.img.new.
if [ "${1:-}" = domain ] && [ -n "${3:-}" ] && [ ! -e $IMAGES/$2.img ]; then
  case "$2" in ''|*[!a-z0-9-]*) echo "bad domain name" >&2; exit 2 ;; esac
  [ -e $IMAGES/$2.img.new ] || { truncate -s ${4:-32}G $IMAGES/$2.img.new; chmod 600 $IMAGES/$2.img.new; }
fi
# The kernel's loop worker reads domain images as SELinux domain 'kernel'; the Magisk module's
# service.sh defines domains_image_file and allows exactly that.
for img in $IMAGES/*.img $IMAGES/*.img.new; do [ -e "$img" ] && chcon u:object_r:domains_image_file:s0 "$img"; done

case "${1:-}" in
  boot|domain|enter) ;;
  *) echo "usage: $0 install TARBALL|boot|domain D [UID [GiB]]|enter [cmd]|down" >&2; exit 2 ;;
esac
exec $BB nsenter --mount=$MNTNS -- /usr/bin/env -i PATH=$PATHIN HOME=/root TERM=${TERM:-xterm} \
  /bin/sh /usr/local/sbin/domains-runtime "$@"

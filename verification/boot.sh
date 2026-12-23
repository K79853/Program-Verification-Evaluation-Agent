#!/busybox sh
set -eu
umask 022
if [ -b /dev/ubdd ]; then
    # This device is a fresh sparse file scoped to this UML invocation.
    /busybox mkswap /dev/ubdd
    /busybox swapon /dev/ubdd
fi
/busybox insmod /squashfs.ko
/busybox insmod /overlay.ko
/busybox mount -t squashfs -o ro /dev/ubdc /lower
/busybox mount -t overlay -o lowerdir=/lower,upperdir=/upper,workdir=/work overlay /job
/busybox mount -t devtmpfs devtmpfs /job/dev
exec /busybox chroot /job /init

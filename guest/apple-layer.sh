test -b /dev/vda
test "$(cat /sys/block/vda/ro)" = 1
chmod 0600 /dev/vda
mount -t squashfs -o ro,nodev,nosuid /dev/vda /runtime

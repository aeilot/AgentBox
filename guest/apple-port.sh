for device in /sys/class/virtio-ports/vport*p1; do
    if [ -r "$device/name" ] && [ "$(cat "$device/name")" = agentbox ]; then
        port="/dev/${device##*/}"
        if [ "$port" != /dev/vport0p1 ]; then
            ln -s "$port" /dev/vport0p1
        fi
        break
    fi
done
test -c /dev/vport0p1

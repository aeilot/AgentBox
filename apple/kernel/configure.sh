#!/bin/sh
# In a fresh Linux source tree, specialize Alpine's pinned aarch64 virt config
# for VZ. The installer checks the resolved .config.
set -eu
sed -E 's/^(CONFIG_[A-Za-z0-9_]+)=m$/# \1 is not set/' "$1" > .config
set --
for option in \
    MODULES KEXEC KEXEC_CORE VIRTUALIZATION KVM ACPI HIBERNATION SUSPEND \
    HOTPLUG_CPU MEMORY_HOTPLUG CPU_IDLE CPU_FREQ NUMA SWAP ZSWAP \
    TRANSPARENT_HUGEPAGE HUGETLBFS BLOCK NETDEVICES NETFILTER NET_SCHED \
    NET_CLS_ACT MPTCP NETWORK_FILESYSTEMS MISC_FILESYSTEMS OF_OVERLAY \
    ARCH_ALPINE ARCH_HISI ARCH_QCOM ARCH_VEXPRESS ARCH_SEATTLE ARCH_THUNDER \
    ARCH_THUNDER2 ARCH_XGENE PCIEASPM PCI_IOV PCI_QUIRKS HOTPLUG_PCI IOMMUFD \
    INPUT SERIO HID_SUPPORT HIDRAW USB_SUPPORT VT SOUND THERMAL GPIO_CDEV \
    PWM RTC_DRV_EFI SERIAL_8250 SERIAL_AMBA_PL011 DEVMEM COREDUMP BPF_SYSCALL \
    DEBUG_FS DEBUG_INFO DEBUG_INFO_BTF DEBUG_INFO_DWARF5 KALLSYMS_ALL \
    FTRACE KPROBES TRACING PROFILING RD_XZ RD_LZMA RD_LZO RD_LZ4 RD_BZIP2 RD_ZSTD
do
    set -- "$@" -d "$option"
done
for option in \
    DEBUG_INFO_NONE VIRTIO_MENU VIRTIO VIRTIO_PCI VIRTIO_CONSOLE PCI PCI_MSI \
    PCI_HOST_GENERIC HW_RANDOM HW_RANDOM_VIRTIO BLK_DEV_INITRD RD_GZIP \
    RANDOMIZE_BASE SLAB_FREELIST_HARDENED FORTIFY_SOURCE
do
    set -- "$@" -e "$option"
done
if [ "${runtime_layer:-0}" = 1 ]; then
    # A single immutable virtio image. No overlay, writable block filesystem,
    # loop devices or raw user space driver interface is needed.
    set -- "$@" -e BLOCK -e BLK_DEV -e VIRTIO_BLK -e MISC_FILESYSTEMS \
        -e SQUASHFS -e SQUASHFS_ZSTD \
        -e SQUASHFS_FILE_DIRECT -d SQUASHFS_FILE_CACHE -e SQUASHFS_DECOMP_SINGLE
    for option in \
        BLK_DEV_LOOP BLK_DEV_RAM BLK_DEV_DM SCSI ATA NVME_CORE MD EXT4_FS \
        OVERLAY_FS FUSE_FS EROFS_FS BTRFS_FS XFS_FS FAT_FS ISO9660_FS \
        SQUASHFS_LZ4 SQUASHFS_LZO SQUASHFS_XZ SQUASHFS_ZLIB SQUASHFS_XATTR
    do
        set -- "$@" -d "$option"
    done
fi
version=-agentbox
if [ -f /vz-boot-seed.h ]; then
    test "$runtime_layer" = 1
    cp /vz-boot-seed.h init/agentbox_vz_boot_seed.h
    cp /vz/init/main.c init/main.c
    cp /vz/drivers/virtio/virtio_pci_modern.c drivers/virtio/virtio_pci_modern.c
    # Refuse offsets or fuzz that modify a different call site.
    sha256sum -c <<'EOF'
103191eba821565c03f172b19c17d8994880207b3dddfb1103a54ce8322b194c  init/main.c
6cb993f9f683f0458a8f32ee12a3c1527d094c22671b86a0eb1ddaa5f63fb350  drivers/virtio/virtio_pci_modern.c
EOF
    # Direct VZ exposes modern virtio over the generic PCI host. Keep the
    # VM generation driver and all entropy sources when dropping Hyper-V.
    set -- "$@" -e RD_LZ4 -e VIRT_DRIVERS -e VMGENID
    for option in \
        PCI_HOST_THUNDER_PEM PCI_HOST_THUNDER_ECAM PCI_XGENE PCI_XGENE_MSI \
        PCI_HISI PCIEPORTBUS VIRTIO_PCI_LEGACY SOCIONEXT_SYNQUACER_PREITS \
        ARM_TIMER_SP804 POWER_RESET_VEXPRESS HYPERV HYPERV_VMBUS EEPROM_93CX6 \
        NETWORK_PHY_TIMESTAMPING DYNAMIC_DEBUG DYNAMIC_DEBUG_CORE
    do
        set -- "$@" -d "$option"
    done
    version=-agentbox-vzseed1
fi
scripts/config "$@" --set-val NR_CPUS 4 --set-val ARCH_MMAP_RND_BITS 28 \
    --set-str SYSTEM_TRUSTED_KEYS "" --set-str SYSTEM_REVOCATION_KEYS "" \
    --set-str LOCALVERSION "$version" -d LOCALVERSION_AUTO
make ARCH=arm64 olddefconfig

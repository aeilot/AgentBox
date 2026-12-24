/* SPDX-License-Identifier: MIT */
/* Included only in the dedicated VZ build of Linux init/main.c. */
#include <linux/init.h>
#include <linux/initrd.h>
#include <linux/random.h>
#include <linux/string.h>

static bool agentbox_vz_requested __initdata;

static int __init agentbox_vz_request(char *value)
{
	if (!value || strcmp(value, "1") || agentbox_vz_requested)
		panic("AgentBox invalid boot mode");
	agentbox_vz_requested = true;
	return 0;
}
early_param("agentbox.vz_seed", agentbox_vz_request);

/*
 * The trusted loader appends one record to its anonymous copy after the
 * shim checks the complete, immutable ramdisk. The tag is framing, not
 * authentication. Never credit bytes from an ordinary published initrd.
 */
static void __init agentbox_vz_boot_seed(void)
{
	static const char tag[] = "ABX-BOOT-SEED-v1";
	const size_t prefix = sizeof(tag) - 1;
	const size_t size = prefix + 64;
	u8 *record;

	if (!agentbox_vz_requested || !initrd_start ||
	    initrd_end <= initrd_start || initrd_mem_end ||
	    initrd_end - initrd_start <= size)
		panic("AgentBox requires a private VZ initrd");

	record = (u8 *)(initrd_end - size);
	if (memcmp(record, tag, prefix) ||
	    !memchr_inv(record + prefix, record[prefix], 64))
		panic("AgentBox invalid VZ boot record");

	/*
	 * Use Linux's normal bootloader trust policy and erase before unpacking.
	 * Retain the original allocation extent for free_initrd_mem().
	 */
	initrd_mem_end = initrd_end;
	initrd_end -= size;
	add_bootloader_randomness(record + prefix, 64);
	memzero_explicit(record, size);
	if (!rng_is_initialized())
		panic("AgentBox boot RNG unavailable");
}

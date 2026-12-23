/* AgentBox local C client. All calls are synchronous. Keep a client and its
 * derived handles on the creating thread. Opaque objects have independent
 * lifetimes. Freeing a handle only frees client memory. Stop, wait and delete
 * explicitly. Never pass freed pointers or overlap input and output storage.
 *
 * Pass NUL-terminated UTF-8 strings. Request IDs may be NULL to generate one.
 * During a call, input arrays must remain valid for the supplied lengths.
 * Use zero-initialized output slots. A successful call has status.code[0] == 0.
 * An interrupted request can return OutcomeUnknown. Reconcile before retrying.
 */
#ifndef AGENTBOX_H
#define AGENTBOX_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct abx_client abx_client;
typedef struct abx_group abx_group;
typedef struct abx_agent abx_agent;
typedef struct abx_output abx_output;

typedef struct {
  char code[48];
  char message[192];
} abx_status;

typedef struct {
  uint64_t version;
  uint64_t reserved_bytes;
  uint32_t leased;
} abx_stats;

typedef struct {
  uint32_t destroyed;
  uint32_t reset_verified;
} abx_receipt;

typedef struct {
  const char *name;
  const char *value;
} abx_env;

typedef struct {
  size_t argc;
  const char *const *argv;
  const uint8_t *input;
  size_t input_len;
  const char *cwd; /* NULL selects /workspace. */
  const abx_env *env;
  size_t env_len;
  uint32_t timeout_s; /* Zero selects 60 seconds. */
  const char *request_id;
} abx_command;

typedef struct {
  const uint8_t *data;
  size_t len;
} abx_bytes;

abx_status abx_client_from_env(abx_client **out);
void abx_client_free(abx_client *client);
abx_status abx_group_create(const abx_client *client, const char *name,
                            uint32_t cpu, uint64_t memory_mib,
                            const char *request_id, abx_group **out);
abx_status abx_group_open(const abx_client *client, const char *id,
                          abx_group **out);
abx_status abx_group_stats(const abx_group *group, abx_stats *out);
abx_status abx_group_resize(const abx_group *group, uint32_t cpu,
                            uint64_t memory_mib, uint64_t version,
                            const char *request_id);
abx_status abx_group_delete(const abx_group *group, uint8_t force,
                            const char *request_id);
void abx_group_free(abx_group *group);

/* One exclusive, private, offline VM with 1 vCPU and 512 MiB guest RAM. */
abx_status abx_group_spawn(const abx_group *group, const char *name,
                           const char *image_digest, uint32_t lease_s,
                           const char *request_id, abx_agent **out);
abx_status abx_group_agent(const abx_group *group, const char *id,
                           abx_agent **out);
abx_status abx_agent_run(const abx_agent *agent, const abx_command *command,
                         abx_output **out);
abx_status abx_agent_stop(const abx_agent *agent, const char *request_id);
abx_status abx_group_wait_reclaimed(const abx_group *group,
                                    const char *batch_id, uint32_t timeout_s,
                                    abx_receipt *out);
void abx_agent_free(abx_agent *agent);

/* Returned strings and byte slices are borrowed until the owning handle is
 * freed. */
const char *abx_group_id(const abx_group *group);
const char *abx_agent_id(const abx_agent *agent);
const char *abx_agent_batch(const abx_agent *agent);
int32_t abx_output_code(const abx_output *output);
abx_bytes abx_output_stdout(const abx_output *output);
abx_bytes abx_output_stderr(const abx_output *output);
void abx_output_free(abx_output *output);

#ifdef __cplusplus
}
#endif
#endif

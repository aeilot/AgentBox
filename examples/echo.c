/* Pipe up to 1 MiB of bytes into this example. The guest exits with 17. */
#include "agentbox.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int ok(abx_status status) {
  if (!status.code[0])
    return 1;
  fprintf(stderr, "%s: %s\n", status.code, status.message);
  return 0;
}

#define CHECK(call)                                                            \
  do {                                                                         \
    if (!ok(call))                                                             \
      goto cleanup;                                                            \
  } while (0)

int main(void) {
  static uint8_t input[1024 * 1024 + 1];
  size_t len = fread(input, 1, sizeof(input), stdin);
  if (ferror(stdin) || len == sizeof(input))
    return 1;
  int rc = 1, deleted = 0;
  abx_client *client = NULL;
  abx_group *created = NULL, *group = NULL;
  abx_agent *launched = NULL, *agent = NULL;
  abx_output *output = NULL;
  abx_stats stats = {0};
  abx_receipt receipt = {0};
  const char *argv[] = {"sh", "-c", "cat; echo \"$WORD\" >&2; exit 17"};
  const abx_env env[] = {{"WORD", "diagnostic"}};
  const abx_command command = {.argc = 3,
                               .argv = argv,
                               .input = input,
                               .input_len = len,
                               .cwd = "/workspace",
                               .env = env,
                               .env_len = 1};
  CHECK(abx_client_from_env(&client));
  CHECK(abx_group_create(client, "c-demo", 1, 768, NULL, &created));
  CHECK(abx_group_open(client, abx_group_id(created), &group));
  abx_client_free(client);
  client = NULL;
  CHECK(abx_group_stats(group, &stats));
  CHECK(abx_group_resize(group, 2, 1536, stats.version, NULL));
  CHECK(abx_group_spawn(group, "echo", getenv("AGENTBOX_IMAGE_DIGEST"), 120,
                        NULL, &launched));
  char id[33];
  if (strlen(abx_agent_id(launched)) != sizeof(id) - 1)
    goto cleanup;
  memcpy(id, abx_agent_id(launched), sizeof(id));
  abx_agent_free(launched);
  launched = NULL;
  CHECK(abx_group_agent(group, id, &agent));
  CHECK(abx_group_stats(group, &stats));
  if (stats.leased != 1 || !stats.reserved_bytes)
    goto cleanup;
  CHECK(abx_agent_run(agent, &command, &output));
  CHECK(abx_agent_stop(agent, NULL));
  CHECK(abx_group_wait_reclaimed(group, abx_agent_batch(agent), 60, &receipt));
  if (receipt.destroyed != 1 || receipt.reset_verified)
    goto cleanup;
  CHECK(abx_group_delete(group, 0, NULL));
  deleted = 1;
  abx_bytes out = abx_output_stdout(output), err = abx_output_stderr(output);
  if (out.len && fwrite(out.data, 1, out.len, stdout) != out.len)
    goto cleanup;
  if (err.len && fwrite(err.data, 1, err.len, stderr) != err.len)
    goto cleanup;
  rc = abx_output_code(output);
cleanup:
  if (created && !deleted)
    ok(abx_group_delete(created, 1, NULL));
  abx_output_free(output);
  abx_agent_free(agent);
  abx_agent_free(launched);
  abx_group_free(group);
  abx_group_free(created);
  abx_client_free(client);
  return rc;
}

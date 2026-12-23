/* Client-side ownership and validation checks. No running service required. */
#include "agentbox.h"
#include <assert.h>
#include <string.h>

int main(void) {
  assert(!strcmp(abx_client_from_env(NULL).code, "InvalidInput"));
  abx_client *client = NULL;
  assert(!abx_client_from_env(&client).code[0]);
  assert(client);
  assert(!strcmp(abx_client_from_env(&client).code, "InvalidInput"));
  abx_group *group = NULL;
  assert(!strcmp(abx_group_open(client, NULL, &group).code, "InvalidInput"));
  assert(!strcmp(abx_group_open(client, "\xff", &group).code, "InvalidInput"));
  assert(!group);
  assert(!abx_group_id(NULL));
  assert(!abx_agent_batch(NULL));
  assert(!abx_output_stdout(NULL).len);
  assert(!abx_output_stderr(NULL).data);
  abx_group_free(NULL);
  abx_agent_free(NULL);
  abx_output_free(NULL);
  abx_client_free(NULL);
  abx_client_free(client);
  return 0;
}

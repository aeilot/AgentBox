// Run with go run ./examples/go. Send bytes on standard input.
// The program propagates the guest's deliberate exit status of 17.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"

	"github.com/aeilot/AgentBox/sdk/go"
)

func run(ctx context.Context) (int, error) {
	client, err := agentbox.FromEnv()
	if err != nil {
		return 1, err
	}
	input, err := io.ReadAll(io.LimitReader(os.Stdin, (1<<20)+1))
	if err != nil {
		return 1, err
	}
	if len(input) > 1<<20 {
		return 1, errors.New("input exceeds 1 MiB")
	}
	created, err := client.Create(ctx, "go-demo", 1, 768, "")
	if err != nil {
		return 1, err
	}
	clean := false
	defer func() {
		if !clean {
			if err := created.Delete(context.Background(), true, ""); err != nil {
				fmt.Fprintln(os.Stderr, "cleanup", created.ID, err)
			}
		}
	}()
	g, err := client.Open(ctx, created.ID)
	if err != nil {
		return 1, err
	}
	updated, err := g.Resize(ctx, 2, 1536, g.Version, "")
	if err != nil {
		return 1, err
	}
	if updated.Version != g.Version+1 {
		return 1, errors.New("missing resize")
	}
	a, err := g.Spawn(ctx, "echo", agentbox.SpawnOptions{Image: os.Getenv("AGENTBOX_IMAGE_DIGEST")})
	if err != nil {
		return 1, err
	}
	stats, err := g.Stats(ctx)
	if err != nil {
		return 1, err
	}
	if stats.Leases.Leased != 1 || stats.Usage.ReservedBytes == 0 {
		return 1, errors.New("missing reservation")
	}
	result, err := a.Run(ctx, []string{"sh", "-c", `cat; echo "$WORD" >&2; exit 17`},
		agentbox.RunOptions{Stdin: input, CWD: "/workspace", Env: map[string]string{"WORD": "diagnostic"}})
	if err != nil {
		return 1, err
	}
	if err = a.Stop(ctx, ""); err != nil {
		return 1, err
	}
	receipt, err := g.WaitReclaimed(ctx, a.BatchID, 60)
	if err != nil {
		return 1, err
	}
	if receipt.Destroyed != 1 {
		return 1, errors.New("expected one private teardown")
	}
	if err = g.Delete(ctx, false, ""); err != nil {
		return 1, err
	}
	clean = true
	if _, err = os.Stdout.Write(result.Stdout); err != nil {
		return 1, err
	}
	if _, err = os.Stderr.Write(result.Stderr); err != nil {
		return 1, err
	}
	return int(result.Code), nil
}

func main() {
	code, err := run(context.Background())
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
	}
	os.Exit(code)
}

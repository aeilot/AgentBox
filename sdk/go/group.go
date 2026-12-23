package agentbox

import "context"

// Config is a snapshot. Pass its version to Resize to reject conflicting edits.
type Config struct {
	ID        string
	Name      string
	CPU       uint32
	MemoryMiB uint64 `json:"memory_mib"`
	Version   uint64
	State     string
}

type Group struct {
	client *Client
	Config
}

type Agent struct {
	group     *Group
	ID        string
	Name      string
	BatchID   string `json:"batch"`
	ExpiresMS int64  `json:"expires_ms"`
}

type Stats struct {
	Config Config
	Usage  struct {
		Complete      bool
		CPUUs         *uint64 `json:"cpu_us"`
		MemoryBytes   *uint64 `json:"memory_current_bytes"`
		ReservedBytes uint64  `json:"reserved_bytes"`
		StorageBytes  uint64  `json:"storage_bytes"`
	}
	Leases struct{ Binding, Leased, Parked, Draining, Resetting uint32 }
}

type ReclaimReport struct {
	Destroyed     uint32
	ResetVerified uint32 `json:"reset_verified"`
}

// SpawnOptions selects an exclusive microVM. Defaults are one vCPU, 512 MiB
// guest RAM, no network, no reuse, a 120 s lease and a 60 s admission timeout.
// Supply a stable RequestID for later reconciliation.
type SpawnOptions struct {
	Image, Network, Reuse, Warm, RequestID              string
	VCPUs, GuestMemoryMiB, LeaseSeconds, TimeoutSeconds uint32
}

func (c *Client) Groups(ctx context.Context) ([]Config, error) {
	var reply struct{ Groups []Config }
	if err := c.call(ctx, fields{"op": "groups"}, "", &reply); err != nil {
		return nil, err
	}
	if reply.Groups == nil {
		return nil, unknown(ctx)
	}
	return reply.Groups, nil
}

func (c *Client) group(ctx context.Context, cmd fields, requestID string) (*Group, error) {
	g := &Group{client: c}
	if err := c.call(ctx, cmd, requestID, &g.Config); err != nil {
		return nil, err
	}
	if g.ID == "" || g.Version == 0 {
		return nil, unknown(ctx)
	}
	return g, nil
}

func (c *Client) Create(ctx context.Context, name string, cpu uint32, memoryMiB uint64, requestID string) (*Group, error) {
	return c.group(ctx, fields{"op": "create", "name": name, "cpu": cpu, "memory_mib": memoryMiB}, requestID)
}

func (c *Client) Open(ctx context.Context, id string) (*Group, error) {
	return c.group(ctx, fields{"op": "open", "group": id}, "")
}

func (g *Group) Stats(ctx context.Context) (Stats, error) {
	var stats Stats
	if err := g.client.call(ctx, fields{"op": "stats", "group": g.ID}, "", &stats); err != nil {
		return Stats{}, err
	}
	if stats.Config.ID != g.ID {
		return Stats{}, unknown(ctx)
	}
	return stats, nil
}

// Resize returns the updated configuration. The original handle stays unchanged.
func (g *Group) Resize(ctx context.Context, cpu uint32, memoryMiB, version uint64, requestID string) (Config, error) {
	updated, err := g.client.group(ctx, fields{"op": "resize", "group": g.ID, "cpu": cpu, "memory_mib": memoryMiB, "version": version}, requestID)
	if err != nil {
		return Config{}, err
	}
	return updated.Config, nil
}

func (g *Group) agents(ctx context.Context, cmd fields, requestID string) ([]*Agent, error) {
	var reply struct{ Agents []*Agent }
	if err := g.client.call(ctx, cmd, requestID, &reply); err != nil {
		return nil, err
	}
	if reply.Agents == nil {
		return nil, unknown(ctx)
	}
	for _, a := range reply.Agents {
		if a == nil || a.ID == "" || a.BatchID == "" {
			return nil, unknown(ctx)
		}
		a.group = g
	}
	return reply.Agents, nil
}

func (g *Group) Agents(ctx context.Context) ([]*Agent, error) {
	return g.agents(ctx, fields{"op": "agents", "group": g.ID}, "")
}

func fallback[T comparable](v, d T) T {
	var zero T
	if v == zero {
		return d
	}
	return v
}

// SpawnMany submits one atomic batch. Every role occupies a separate VM.
func (g *Group) SpawnMany(ctx context.Context, names []string, o SpawnOptions) ([]*Agent, error) {
	profile := fields{"image": o.Image, "isolation": "microvm", "sharing": "exclusive",
		"network": fallback(o.Network, "none"), "reuse": fallback(o.Reuse, "none"),
		"vcpus": fallback(o.VCPUs, 1), "guest_memory_mib": fallback(o.GuestMemoryMiB, 512)}
	agents, err := g.agents(ctx, fields{"op": "spawn", "group": g.ID, "names": names, "profile": profile,
		"warm": fallback(o.Warm, "prefer"), "lease_s": fallback(o.LeaseSeconds, 120),
		"timeout_s": fallback(o.TimeoutSeconds, 60)}, o.RequestID)
	if err != nil {
		return nil, err
	}
	if len(agents) != len(names) {
		return nil, unknown(ctx)
	}
	for i, a := range agents {
		if a.Name != names[i] || (o.RequestID != "" && a.BatchID != o.RequestID) {
			return nil, unknown(ctx)
		}
	}
	return agents, nil
}

func (g *Group) Spawn(ctx context.Context, name string, o SpawnOptions) (*Agent, error) {
	agents, err := g.SpawnMany(ctx, []string{name}, o)
	if err != nil {
		return nil, err
	}
	return agents[0], nil
}

func (a *Agent) Stop(ctx context.Context, requestID string) error {
	return a.group.client.call(ctx, fields{"op": "stop", "agent": a.ID, "group": a.group.ID}, requestID, &struct{}{})
}

// WaitReclaimed waits for all reservations in the batch to settle.
func (g *Group) WaitReclaimed(ctx context.Context, batch string, timeoutSeconds uint32) (ReclaimReport, error) {
	var r ReclaimReport
	err := g.client.call(ctx, fields{"op": "reclaimed", "group": g.ID, "batch": batch, "timeout_s": timeoutSeconds}, "", &r)
	return r, err
}

func (g *Group) Delete(ctx context.Context, force bool, requestID string) error {
	return g.client.call(ctx, fields{"op": "delete", "group": g.ID, "force": force}, requestID, &struct{}{})
}

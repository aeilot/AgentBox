"""Run the pinned BoxLite AI Pipeline twice, then verify six independent handovers."""

import subprocess
import sys
from collections import Counter
from uuid import uuid4

from harness import Host, options


def verify(log):
    counts = Counter(item["kind"] for item in log)
    for kind, n in {
        "prewarm": 1,
        "create": 2,
        "prepared": 3,
        "reserve": 3,
        "bind": 6,
        "leased": 2,
        "exec": 6,
        "revoked": 6,
        "reset_ok": 6,
        "deleted": 2,
        "pool_cpu": 6,
        "quarantine": 0,
        "destroyed": 0,
    }.items():
        assert counts[kind] == n, (kind, counts)
    assert len({r["details"]["owner"] for r in log if r["kind"] == "create"}) == 2
    initial = {}
    generation = {}
    active = {}
    batches = {}
    challenges = set()
    identities = set()
    closed = set()
    for row in log:
        kind, data = row["kind"], row["details"]
        slot, agent = data.get("slot"), data.get("agent")
        if kind in ("prepared", "reset_ok"):
            proof = data["proof"]
            identity = (proof["boot_id"], proof["vm_pid"])
            if kind == "prepared":
                assert slot not in initial
                initial[slot] = identity
                generation[slot] = 0
            else:
                assert agent in closed and active.pop(slot) == agent
                assert initial[slot] == identity
                generation[slot] += 1
            assert proof["generation"] == generation[slot]
            assert proof["verification"] not in challenges
            challenges.add(proof["verification"])
            assert proof["guest_identity"] not in identities
            identities.add(proof["guest_identity"])
            assert len(proof["baseline_sha256"]) == 64
        if kind == "bind":
            assert slot in initial and slot not in active
            assert data["generation"] == generation[slot]
            group = data["group"]
            batches.setdefault(group, set()).add(slot)
            assert data["generation"] == len(batches) - 1
            active[slot] = agent
        if kind == "revoked":
            assert active[slot] == agent and agent not in closed
            closed.add(agent)
    assert len({pid for _, pid in initial.values()}) == 3
    assert len({boot for boot, _ in initial.values()}) == 3
    assert len(batches) == 2 and all(slots == initial.keys() for slots in batches.values())
    assert not active and set(generation.values()) == {2}
    print("PASS  2 principals, 3 original VMs, 6 verified resets, 0 replacements")


def main():
    args = options()
    with Host(args) as host:
        for side in ("A", "B"):
            host.provision(side)
            env = dict(host.env(side), AGENTBOX_TRIAL_SIDE=side, AGENTBOX_RUN_ID=uuid4().hex)
            subprocess.run([sys.executable, args.pipeline], env=env, timeout=210, check=True)
        verify(host.audit())
        inventory = host.inspect()
        assert inventory["ledger"] == "ok"
        assert inventory["groups_mib"] == 0
        assert inventory["reserved_mib"] == inventory["pool_mib"] == 2304
        assert inventory["states"]["ready"]["count"] == inventory["slots"] == 3
        assert inventory["reset_verified"] == 6
        if not args.dev:
            cpu = inventory["settled_cpu_us"]
            assert cpu["pool"] and cpu["groups"] and cpu["unknown_intervals"] == 0


if __name__ == "__main__":
    main()

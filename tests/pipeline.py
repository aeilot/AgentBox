"""Run two independent BoxLite AI Pipeline callers under both host policies."""

import asyncio
import subprocess
import sys
from collections import Counter
from uuid import uuid4

from faults import eventually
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
            identity = (proof["boot_id"], proof["vm_pid"], proof["baseline_sha256"])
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
    assert len({pid for _, pid, _ in initial.values()}) == 3
    assert len({boot for boot, _, _ in initial.values()}) == 3
    assert len(batches) == 2 and all(slots == initial.keys() for slots in batches.values())
    assert not active and set(generation.values()) == {2}
    print("PASS  2 principals, 3 original VMs, 6 verified resets, 0 replacements")


def verify_replacement(log):
    counts = Counter(item["kind"] for item in log)
    assert counts["reset_ok"] == counts["quarantine"] == 0
    assert counts["reserve"] == counts["prepared"] == 9  # six used, three replenished
    assert counts["bind"] == counts["revoked"] == counts["exec"] == counts["destroyed"] == 6
    assert counts["leased"] == counts["deleted"] == 2
    assert len({r["details"]["owner"] for r in log if r["kind"] == "create"}) == 2
    prepared = {r["details"]["slot"]: r["details"]["proof"] for r in log if r["kind"] == "prepared"}
    assert len({p["boot_id"] for p in prepared.values()}) == 9
    assert all(p["generation"] == 0 and p["baseline_sha256"] is None for p in prepared.values())
    used = {r["details"]["slot"] for r in log if r["kind"] == "bind"}
    assert len(used) == 6 and used <= prepared.keys()
    assert used == {r["details"]["slot"] for r in log if r["kind"] == "destroyed"}
    print("PASS  2 principals, 6 distinct single-use VMs, 3 prebooted replacements, 0 restores")


def exercise(args, strategy):
    snapshot = strategy == "snapshot"
    with Host(args, pool=snapshot, target=0 if snapshot else 3) as host:
        for side in ("A", "B"):
            host.provision(side)
            env = dict(
                host.env(side),
                AGENTBOX_TRIAL_SIDE=side,
                AGENTBOX_RUN_ID=uuid4().hex,
                AGENTBOX_POOL_STRATEGY=strategy,
            )
            subprocess.run([sys.executable, args.pipeline], env=env, timeout=210, check=True)
        if snapshot:
            verify(host.audit())
        else:
            asyncio.run(eventually(lambda: host.pool_status()["states"] == {"ready": 3}))
            verify_replacement(host.audit())
        inventory = host.inspect()
        assert inventory["ledger"] == "ok"
        assert inventory["groups_mib"] == 0
        assert inventory["reserved_mib"] == inventory["pool_mib"] == 2304
        assert inventory["states"]["ready"]["count"] == inventory["slots"] == 3
        assert inventory["reset_verified"] == (6 if snapshot else 0)
        if not args.dev:
            cpu = inventory["settled_cpu_us"]
            assert cpu["pool"] and cpu["groups"] and cpu["unknown_intervals"] == 0
        host.verify_history(inventory)
        host.proc.terminate()
        assert host.proc.wait(30) == 0
        final = host.inspect()
        assert final["slots"] == final["reserved_mib"] == 0
        host.verify_history(final, empty=True)
        print(f"PASS  {strategy} ledger replay, 0 slots and 0 MiB reserved after shutdown")


if __name__ == "__main__":
    args = options()
    for strategy in ("replace", "snapshot"):
        exercise(args, strategy)

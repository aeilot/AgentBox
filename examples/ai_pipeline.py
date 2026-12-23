#!/usr/bin/env python3
"""
BoxLite AI Pipeline adapted to the AgentBox Group SDK.

Adapted from boxlite-ai/boxlite at 911b12897b92ffbc34fd0d07bc355cc743e23652.
The host lifecycle, routing module and result checks were changed for AgentBox.
See third_party/boxlite/LICENSE and third_party/boxlite/NOTICE (Apache-2.0).

Each caller runs one Group with three exclusive microVM leases.
  Coder -> Reviewer -> Tester

Three agents work together in isolated VMs:
1. Coder   - Generates Python code for a given task
2. Reviewer - Reviews code, forwards to tester for validation
3. Tester  - Executes code in isolation, runs assertions

Key demonstration points:
- Ray-style decorator API (no code strings!)
- Self-contained synchronous handlers sent to the guest as source
- Pipeline pattern (code flows through multiple stages)
- Nested messaging (reviewer calls tester, then responds to coder)
- Pub/Sub events (pipeline_complete broadcast to all agents)

See docs/ai-pipeline.md for provisioning and trial settings.
"""

import asyncio
import logging
import os

from agentbox import Client, Group
from agentbox.orchestration import bind

# Enable logging to see message routing
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
)


NAMES = ("coder", "reviewer", "tester")


async def main():
    # One stable ID per independent invocation, retained across transport retries.
    run_id = os.environ["AGENTBOX_RUN_ID"]
    side = os.environ["AGENTBOX_TRIAL_SIDE"]
    if side not in ("A", "B"):
        raise ValueError("AGENTBOX_TRIAL_SIDE must be A or B")
    strategy = os.environ.get("AGENTBOX_POOL_STRATEGY", "replace")
    client = Client.from_env()
    if strategy not in ("replace", "snapshot") or (await client.info())["pool_strategy"] != strategy:
        raise RuntimeError("Requested warm pool policy is unavailable")
    batch_id = f"{run_id}/batch"
    profile = dict(
        image=os.environ["AGENTBOX_IMAGE_DIGEST"],
        isolation="microvm",
        sharing="exclusive",
        reuse="fresh" if strategy == "replace" else "global",
        vcpus=1,
        guest_memory="512MiB",
        network="none",
    )
    group = await Group.create(
        client=client,
        name=f"ai-pipeline-{run_id}",
        cpu=3,
        memory=os.environ["AGENTBOX_GROUP_MEMORY"],
        request_id=f"{run_id}/group",
    )
    try:
        if side == "A":
            # This hint neither reserves capacity nor confirms readiness.
            await group.prewarm(count=3, request_id=f"{run_id}/warm", **profile)
        result = await run_round(group, profile, batch_id)
        report = await group.wait_reclaimed(batch_id, timeout_s=120)
        expected = (0, len(NAMES)) if strategy == "replace" else (len(NAMES), 0)
        if (report.reset_verified, report.destroyed) != expected:
            raise RuntimeError("Batch receipts do not match the requested pool policy")
        if result["status"] != "success":
            raise RuntimeError("AI Pipeline failed")
        print(f"[host] Pipeline succeeded, {report.reset_verified} resets verified, "
              f"{report.destroyed} VMs destroyed")
    finally:
        await group.delete(force=True, request_id=f"{run_id}/delete")


async def run_round(group, profile, batch_id):
    agents = await group.spawn_many(
        names=NAMES, warm="required", timeout_s=60, lease_s=120,
        request_id=batch_id, **profile,
    )
    # Local routing only. Exiting this scope revokes all three leases.
    async with bind(
        agents,
        requests={("coder", "reviewer"), ("reviewer", "tester")},
        events={("coder", "pipeline_complete"): ("reviewer", "tester")},
        request_timeout_s=30,
    ) as pipeline:
        coder, reviewer, tester = pipeline.roles

        # ====================================================================
        # REVIEWER: Reviews code quality and forwards to tester
        # ====================================================================
        @reviewer.on_message
        def handle_review(sender, data):
            import sys
            from agentbox_guest import send_message

            action = data.get("action")
            if action == "review":
                code = data.get("code", "")
                tests = data.get("tests", "")
                task = data.get("task", "unknown")

                print(
                    f"[reviewer] Reviewing code from {sender} for: {task}",
                    file=sys.stderr,
                )

                if not code.strip():
                    return {"approved": False, "reason": "Empty code"}
                if "def " not in code:
                    return {"approved": False, "reason": "No function definition found"}

                print(
                    "[reviewer] Syntax looks good, sending to tester...",
                    file=sys.stderr,
                )
                test_result = send_message(
                    "tester", {"action": "test", "code": code, "tests": tests}
                )
                print(f"[reviewer] Test result: {test_result}", file=sys.stderr)

                if test_result.get("passed"):
                    return {"approved": True, "test_output": test_result.get("output")}
                else:
                    return {
                        "approved": False,
                        "reason": f"Tests failed: {test_result.get('error')}",
                    }

            return {"error": f"Unknown action: {action}"}

        @reviewer.on_event("pipeline_complete")
        def reviewer_on_complete(data):
            import sys

            print(
                f"[reviewer] Pipeline complete: {data.get('status')}", file=sys.stderr
            )

        # ====================================================================
        # TESTER: Executes code in isolation and runs test assertions
        # ====================================================================
        @tester.on_message
        def handle_test(sender, data):
            import sys

            action = data.get("action")
            if action == "test":
                code = data.get("code", "")
                tests = data.get("tests", "")
                print(f"[tester] Running tests from {sender}...", file=sys.stderr)

                # Combine code and tests
                full_code = code + "\n" + tests

                namespace = {}
                try:
                    exec(full_code, namespace)
                    print("[tester] All tests passed!", file=sys.stderr)
                    return {"passed": True, "output": "All tests passed"}
                except AssertionError as e:
                    print(f"[tester] Test assertion failed: {e}", file=sys.stderr)
                    return {"passed": False, "error": str(e)}
                except Exception as e:
                    print(f"[tester] Execution error: {e}", file=sys.stderr)
                    return {"passed": False, "error": str(e)}

            return {"error": f"Unknown action: {action}"}

        @tester.on_event("pipeline_complete")
        def tester_on_complete(data):
            import sys

            status = data.get("status", "unknown")
            if status == "success":
                print("[tester] Pipeline succeeded!", file=sys.stderr)
            else:
                print(
                    f"[tester] Pipeline failed: {data.get('reason')}", file=sys.stderr
                )

        # ====================================================================
        # CODER: Generates code and submits for review (one-shot task)
        # ====================================================================
        @coder.task
        def coder_main():
            import sys
            from agentbox_guest import send_message, publish_event

            print("[coder] Starting code generation agent...", file=sys.stderr)

            task = "fibonacci function"
            print(f"[coder] Generating code for: {task}", file=sys.stderr)

            # Simulated AI code generation
            generated_code = """
def fibonacci(n):
    if n <= 0:
        return 0
    elif n == 1:
        return 1
    else:
        a, b = 0, 1
        for _ in range(2, n + 1):
            a, b = b, a + b
        return b
"""

            test_code = """
assert fibonacci(0) == 0, "fib(0) should be 0"
assert fibonacci(1) == 1, "fib(1) should be 1"
assert fibonacci(10) == 55, "fib(10) should be 55"
assert fibonacci(20) == 6765, "fib(20) should be 6765"
"""

            print("[coder] Sending code to reviewer...", file=sys.stderr)
            review_result = send_message(
                "reviewer",
                {
                    "action": "review",
                    "code": generated_code,
                    "tests": test_code,
                    "task": task,
                },
            )

            print(f"[coder] Review result: {review_result}", file=sys.stderr)

            if review_result.get("approved"):
                print(
                    "[coder] Code approved! Publishing completion event.",
                    file=sys.stderr,
                )
                publish_event("pipeline_complete", {"status": "success", "task": task})
            else:
                reason = review_result.get("reason", "unknown")
                print(f"[coder] Code rejected: {reason}", file=sys.stderr)
                publish_event(
                    "pipeline_complete", {"status": "failed", "reason": reason}
                )

            print("[coder] Done!", file=sys.stderr)

        # Start agents
        print("[host] Starting receiver agents...")
        await reviewer.run()
        await tester.run()

        await pipeline.wait_ready(reviewer, tester, timeout_s=30)

        print("[host] Starting coder agent (initiates pipeline)...")
        print()
        await coder.run()

        exit_code = await coder.wait()
        print()
        print(f"[host] Coder finished with exit code: {exit_code}")

        if exit_code != 0:
            raise RuntimeError(f"coder exited with {exit_code}")
        # Read the recorded event even when it arrived before wait() returned.
        outcome = await pipeline.outcome("coder", "pipeline_complete", timeout_s=30)
        if outcome["status"] not in ("success", "failed"):
            raise ValueError("Invalid pipeline outcome")
        return outcome


if __name__ == "__main__":
    asyncio.run(main())

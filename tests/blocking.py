"""Run the blocking client on the main thread and in a worker."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from harness import Host, options

# isort: split
from agentbox import sync


def main():
    with Host(options(), slots=1, pool=False) as host:
        host.provision("sync", allow=False)
        with patch.dict("os.environ", host.env("sync")), sync.Client.from_env() as client:
            assert client.info()["image"] == host.digest
            group = client.create(name="blocking", cpu=1, memory=768)
            group.resize(cpu=2)
            assert group.version == 2 and client.open(group.id).version == 2
            with ThreadPoolExecutor(max_workers=2) as pool:
                assert (
                    list(pool.map(lambda _: client.groups()[0]["id"], range(8))) == [group.id] * 8
                )
                try:
                    with group.lease("worker", image=host.digest) as agent:
                        assert group.agents()[0].id == agent.id
                        payload = bytes(range(256)) * 270
                        answer = pool.submit(agent.run, ["cat"], stdin=payload).result()
                        assert answer.code == 0 and answer.stdout == payload
                        group.put("data", answer.stdout)
                        source = host.root / "file"
                        local = host.root / "copy"
                        source.write_bytes(payload)
                        agent.copy_in(source, "/workspace/file")
                        agent.copy_out("/workspace/file", local)
                        assert local.read_bytes() == payload
                        raise LookupError("application exception")
                except LookupError as exc:
                    assert str(exc) == "application exception"
            assert not group.agents() and not group.stats()["leases"]["leased"]
            assert group.wait_reclaimed(agent.batch_id).destroyed == 1
            assert group.get("data") == payload
            assert group.artifacts()[0].key == "data" and group.remove("data")
        client.close()
        try:
            client.info()
            raise AssertionError("closed client accepted a call")
        except RuntimeError:
            pass
        with sync.Client(host.socket, (host.root / "sync").read_text().strip()) as other:
            other.open(group.id).delete()
        host.verify_history(host.inspect(), empty=True)
        print("PASS  blocking client, concurrent callers, context cleanup and reopen")


if __name__ == "__main__":
    main()

# Direct VZ and Apple Containerization, cold

**AgentBox's direct VZ path started a VM in 133.4 ms at the median, against 194.1 ms with Apple's Containerization 0.61.0 framework.** It was faster in all 24 pairs on one Apple M4. Most of that lead comes from the smaller guest. With the same guest on both sides the paired lead was 3.0 ms.

Medians in milliseconds. The paired column is direct VZ minus Containerization.

| Configuration | Clock | Direct VZ | Containerization | Paired | VZ faster |
| --- | --- | ---: | ---: | ---: | ---: |
| Own guest each | Cold spawn | 133.36 | 194.15 | −60.55 | 24/24 |
| Own guest each | First correct result | 155.59 | 216.14 | −60.67 | 24/24 |
| Own guest each | Execute | 22.59 | 21.72 | +0.52 | 8/24 |
| Own guest each | Reclaim | 5.43 | 5.39 | −0.01 | 12/24 |
| Own guest each | Lifecycle | 160.77 | 221.59 | −60.52 | 24/24 |
| Same guest | Cold spawn | 189.65 | 193.18 | −3.02 | 21/24 |
| Same guest | First correct result | 211.13 | 215.09 | −4.21 | 21/24 |
| Same guest | Lifecycle | 216.29 | 220.61 | −4.42 | 21/24 |

- **Own guest each** gives direct VZ the seeded lean guest. The [Containerization adapter](../../../apple/Sources/AgentBoxApple/Containerization.swift) does not support the boot seed, so it uses the common layered guest.
- **Same guest** boots the common layered guest on both sides, without a boot seed. Only the worker differs.
- Both paths use Virtualization.framework, so this is not a comparison of two hypervisors.

## What was compared

Both sides ran under the same AgentBox daemon, with the same device configuration, control protocol and resource limits. The Containerization side is an AgentBox worker that uses Apple's Swift package to configure and run the VM. **It is not Apple's `container` command**, its service, its default kernel or its default init. Those were not measured.

Every command used a new, exclusive, offline VM with 1 vCPU and 512 MiB, and the same Python probe. Each run has 12 measured pairs in alternating order after one excluded pair. The second run reverses the order. No run used a warm VM or a snapshot. [Build identities](builds.json) are recorded.

These are short samples from one host in normal use, macOS 27.2.1 build 26B131. They support no claim about long runs, tail latency or other Macs.

## Check or repeat

```sh
python3.12 -B docs/evidence/apple-containerization-cold/verify.py
(cd docs/evidence/apple-containerization-cold && shasum -a 256 -c SHA256SUMS)
```

Build [both workers](../../../apple/README.md) and the guests, then use `tests/apple_cold.py --containerization-worker PATH`. Add `--containerization-image DIR` to give that side its own guest.

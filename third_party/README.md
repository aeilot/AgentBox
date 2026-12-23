# Third-party material

The adapted [AI Pipeline example](../examples/ai_pipeline.py) and [migration patch](../docs/ai-pipeline.patch) use the [BoxLite host example](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/examples/python/07_advanced/ai_pipeline/host.py) at commit `911b12897b92ffbc34fd0d07bc355cc743e23652`. The host lifecycle, routing module, and result checks were changed. See the upstream [Apache 2.0 license](boxlite/LICENSE) and [original repository notices](boxlite/NOTICE). The other components listed in those upstream notices are outside the scope of this adaptation.

The guest builder downloads unmodified Alpine packages and selects files for a local initramfs. The repository contains their filenames and SHA-256 hashes. QEMU, kernels, initramfs images, package archives and BoxLite binaries are not shipped here. Before distributing any generated image, review its constituent licenses and source distribution obligations.

The Linux distribution includes [musl 1.2.5 copyright notices](musl/COPYRIGHT) from the [upstream source mirror](https://github.com/ifduyue/musl/blob/v1.2.5/COPYRIGHT). The release builder collects the corresponding Cargo package notices and Rust library notices under `licenses/` in each host archive. Its Cargo inventory includes build and test dependencies. The distribution contains no prebuilt guest or QEMU executable.

The project’s [MIT license](../LICENSE) applies to original AgentBox code. Each third-party component retains its own terms.

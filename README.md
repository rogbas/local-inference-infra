# Local inference lab for a 64 GB Apple Silicon Mac

Start with a single K3s node in a dedicated Colima profile. A request goes from your Mac through a loopback port-forward to Envoy. The llm-d endpoint picker selects a ready vLLM worker from the Kubernetes InferencePool. The worker generates tokens on the VM's ARM CPUs. One replica lets you learn the request path, inspect the pool and watch model startup before experimenting with scheduling across replicas. [llm-d router](https://github.com/llm-d/llm-d-router/tree/v1.0.0/config/charts) · [vLLM CPU backend](https://docs.vllm.ai/en/stable/getting_started/installation/cpu/)

## Stage 1 — CPU inference in Kubernetes

Use native arm64 macOS, Homebrew and Make (included with the Xcode Command Line Tools). Install the CLI dependencies once. The first deployment needs internet access for K3s, container images, CRDs, the Helm chart and public model weights.

```sh
brew install colima kubectl helm jq
make up
make status
make serve
```

Leave the port-forward running. In a second terminal, run `make smoke` to generate an answer through llm-d. OpenAI-compatible clients can use `http://127.0.0.1:8000/v1`, model ID `lab`, and a placeholder API key if the client requires one. The lab endpoints use loopback and accept requests without authentication.

The VM defaults to 6 vCPUs, 20 GiB memory and a 60 GiB virtual disk. The CPU worker runs Qwen2.5-0.5B-Instruct in FP32 with four inference threads, a 2 GiB KV cache and a 2,048-token context. The 12 GiB model-cache claim uses K3s local-path storage inside the VM. These defaults leave room on a 64 GB Mac for macOS and the optional native server.

| To change | Edit |
| --- | --- |
| VM size and K3s version | Make variables, for example `make up CPU=8 MEMORY=24` on first start. Keep at least 6 vCPUs with the default pod requests. |
| CPU model, revision, image, threads or worker memory | `k8s/worker.yaml`. Keep the revision paired with the model. |
| Model cache capacity | `k8s/cache.yaml` before provisioning the volume. |
| Router selector and resource requests | `helm/router-values.yaml`. Keep the selector aligned with the worker pod labels. |

Run `make render` to inspect the Kustomize output and versioned Helm chart without a cluster. Run `make deploy` to reconcile edits against the running lab. All cluster commands target the named context `colima-inference-lab`.

If startup stalls, inspect scheduling, image pulls and model loading:

```sh
kubectl --context colima-inference-lab -n inference get events --sort-by=.lastTimestamp
kubectl --context colima-inference-lab -n inference logs deploy/vllm-cpu
kubectl --context colima-inference-lab -n inference logs deploy/router-epp -c epp
```

## Stage 2 — Apple GPU inference on demand

On Apple Silicon with macOS 15 or newer, run the following when you want to try the GPU. The first invocation installs the upstream stable Homebrew formula and downloads a separate small model. vLLM-Metal runs in the foreground on macOS, where it can access Metal and unified memory. [vLLM-Metal installation and examples](https://github.com/vllm-project/vllm-metal)

```sh
make metal
# In a second terminal, once startup completes
make metal-smoke
```

Point the same client at `http://127.0.0.1:8001/v1` with model ID `lab`. This endpoint calls Qwen3.5-0.8B directly on the host. Requests to port 8000 continue through llm-d to the CPU model. The different default models make this a functional comparison. For performance measurements, select matching weights, precision, prompts and generation limits on both paths. Override the native model with `make metal METAL_MODEL=...`. The Metal formula follows the stable Homebrew release available at installation time.

## Stop and resume

Ctrl-C stops each foreground server or port-forward. Run `make stop` to shut down the lab VM and retain its model cache. Resume with `make up` and `make serve`. To permanently discard the cluster and its volumes, explicitly run `colima delete --profile inference-lab`. The native model cache lives separately under the host's Hugging Face cache directory.

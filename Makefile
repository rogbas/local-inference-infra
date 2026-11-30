PROFILE := inference-lab
CONTEXT := colima-$(PROFILE)
K := kubectl --context $(CONTEXT)
NS := inference
CPU ?= 6
MEMORY ?= 20
DISK ?= 60
K3S_VERSION ?= v1.37.2+k3s1
ROUTER_CHART ?= oci://ghcr.io/llm-d/charts/llm-d-router-standalone
ROUTER_FLAGS := --version v1.0.0 --namespace $(NS) -f helm/router-values.yaml
GAIE_CRDS := https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.6.2/v1-manifests.yaml
ROUTER_CRDS := https://github.com/llm-d/llm-d-router/releases/download/v1.0.0/manifests.yaml
PORT ?= 8000
METAL_PORT ?= 8001
METAL_MODEL ?= Qwen/Qwen3.5-0.8B
METAL_FORMULA := vllm-project/vllm-metal/vllm-metal

.PHONY: help up cluster deploy render serve smoke status stop metal-install metal metal-smoke
help:
	@echo 'make up       Start the CPU lab (Colima, vLLM and llm-d)'
	@echo 'make serve    Forward the router to localhost in this terminal'
	@echo 'make smoke    Generate a short answer through the router'
	@echo 'make status   Inspect lab workloads and storage'
	@echo 'make stop     Stop the VM and retain its model cache'
	@echo 'make render   Render the Kubernetes resources and Helm chart'
	@echo 'make metal    Install and serve vLLM-Metal on localhost'
	@echo 'make metal-smoke   Test the native GPU server'

up: cluster
	$(MAKE) deploy

cluster:
	colima start --profile $(PROFILE) --activate=false --arch aarch64 --vm-type vz \
		--runtime containerd --cpu $(CPU) --memory $(MEMORY) --disk $(DISK) \
		--kubernetes --kubernetes-version '$(K3S_VERSION)'
	$(K) wait --for=condition=Ready node --all --timeout=5m

deploy:
	$(K) apply --server-side -f $(GAIE_CRDS) -f $(ROUTER_CRDS)
	$(K) wait --for=condition=Established --timeout=2m crd/inferencepools.inference.networking.k8s.io \
		crd/inferenceobjectives.llm-d.ai crd/inferencemodelrewrites.llm-d.ai
	$(K) apply -k k8s
	helm upgrade --install router $(ROUTER_CHART) $(ROUTER_FLAGS) --kube-context $(CONTEXT) --wait --timeout 15m
	$(K) -n $(NS) rollout status deployment/vllm-cpu --timeout=20m

render:
	@kubectl kustomize k8s
	@helm template router $(ROUTER_CHART) $(ROUTER_FLAGS)

serve:
	$(K) -n $(NS) port-forward --address 127.0.0.1 svc/router-epp $(PORT):8081

status:
	$(K) -n $(NS) get pods,svc,pvc,inferencepools -o wide

stop:
	colima stop --profile $(PROFILE)

metal-install:
	@test "`uname -m`" = arm64 && test "`uname -s`" = Darwin && test "`sw_vers -productVersion | cut -d. -f1`" -ge 15 || { echo 'Metal requires an Apple Silicon Mac on macOS 15 or newer'; exit 1; }
	brew tap vllm-project/vllm-metal https://github.com/vllm-project/vllm-metal
	@brew list --versions $(METAL_FORMULA) >/dev/null || brew install $(METAL_FORMULA)

metal: metal-install
	"`brew --prefix $(METAL_FORMULA)`/bin/vllm" serve "$(METAL_MODEL)" --served-model-name lab \
		--host 127.0.0.1 --port $(METAL_PORT) --max-model-len 2048 --gpu-memory-utilization 0.25

metal-smoke:
	$(MAKE) smoke PORT=$(METAL_PORT)

smoke:
	@curl -fsS --max-time 180 http://127.0.0.1:$(PORT)/v1/chat/completions \
		-H 'Content-Type: application/json' \
		-d '{"model":"lab","messages":[{"role":"user","content":"Name the capital of France."}],"max_tokens":64,"temperature":0}' \
		| jq -er '.choices[0].message | (.content // .reasoning // "") | select(length > 0)'

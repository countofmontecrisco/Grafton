# Use MLX from a project VM

[Overview](../README.md) · [Mac tools](mac-broker.md) · [Grants](api.md) · [T3 sessions](nodes.md)

A program in `/workspace` can send chat requests to an existing MLX service on the Mac. It sees the same local API address in each project. The Mac chooses the destination and checks the requested model against that VM’s grant.

The inference process, model files and GPU execution stay on the Mac. The Linux program uses HTTP. This grant provides neither a Metal device in the guest nor a way to run arbitrary MLX or Python code on the host. T3’s own provider selection stays in T3.

## Grant access on the Mac

Use a trusted MLX service already listening on Mac loopback and serving `/v1/chat/completions`. Set `MLX_PORT` in your Mac shell to that service’s TCP port. The examples use `default_model` as the ID. If your service uses another ID, change it in both the grant and the request.

For a running `work` project that also uses [Mac tools](mac-broker.md), run these commands on the Mac.

```sh
grafton policy work
grafton configure work --mac-tools --idle-seconds 3600 \
  --model default_model --port "${MLX_PORT:?Set the MLX service port}" \
  --gpu-slots 1 --gpu-tokens-per-minute 4096
grafton open work
```

`configure` replaces previous grants. Repeat any file, network or Simulator grants you want to keep. Omit `--mac-tools` if you only want MLX. You can also supply the model and port together when creating a VM with `grafton up`. Grafton records the port for inference so it cannot later be reused for a browser preview.

## Call the service in the VM

The developer image sets `OPENAI_BASE_URL` to `http://127.0.0.1:8766/v1`. Use it from the guest shell, a project script or a T3 tool call. No Mac address, host API key or external network grant is required in the guest.

```sh
curl -fsS "$OPENAI_BASE_URL/models"
curl -fsS "$OPENAI_BASE_URL/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"default_model","max_tokens":64,"messages":[{"role":"user","content":"Reply with one word: apple"}]}'
```

The first request lists the single ID in the current policy. It does not contact the model. The second sends the message to the service and returns its response. Check `choices[0].message` in the returned JSON.

## Sharing and limits

Multiple VMs can use the same service. Each VM needs its own grant. Everyone with access to that VM can use it. Treat the Mac service as a recipient of the prompt and any source code included in it. Its logging, storage and caching policies still apply. Keep control of the host port and remove the grant before repurposing the service.

- `--gpu-slots 1` allows one in-flight inference request from this VM. The per-VM default is two. Set it to zero to pause generation.
- The Mac account also has a shared limit of two concurrent requests by default, across all project VMs. A larger per-VM limit cannot raise it. On the Mac, `grafton model slots` shows the current shared limit. `grafton model slots N` sets it to a value from 1 to 24. This affects other projects, so check their usage before changing it.
- `--gpu-tokens-per-minute 4096` limits the sum of requested `max_tokens` in each clock minute. Grafton reserves the requested maximum before sending the request, even if the reply is shorter. The default limit is zero, which disables this budget. A request without `max_tokens` reserves 4096.
- These controls limit requests. They do not partition the GPU or reserve a fixed amount of memory.

## Troubleshooting and revocation

| Result | Check on the Mac |
| --- | --- |
| HTTP 403 | Check the grant and exact model ID. Use a command-line client and a JSON request with text messages. |
| HTTP 429 | Check the VM’s concurrency and token budget, the requested `max_tokens` and shared capacity. |
| HTTP 502 | Check that the intended service still owns the port and accepts the chat request. |
| The model appears but chat fails | Listing reflects the grant. A successful completion verifies the service. |

Run `grafton audit work` on the Mac to check request paths and status codes. The gateway audit excludes the prompt and reply. For this example, `grafton configure work --mac-tools --idle-seconds 3600` removes MLX access while keeping the Mac tools grant. The [live test](../tests/mlx_gateway.py) checks generation from two VMs, denial before assignment, request limits and revocation.

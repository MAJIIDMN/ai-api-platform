# Internal contracts as Protobuf

These files describe the calls the services make to each other. Today those calls are JSON over
HTTP ([ADR 0002](../docs/adr/0002-rest-between-services-first.md)); nothing in the repository
generates or runs gRPC code yet.

`tests/test_proto.py` compares the messages with the Pydantic models in
[`src/apiplatform/contracts.py`](../src/apiplatform/contracts.py), so the two cannot drift apart
unnoticed. Compile the files without installing anything into the project:

```bash
mkdir -p runs/proto
uvx --from grpcio-tools python -m grpc_tools.protoc -I proto --python_out runs/proto proto/apiplatform/v1/*.proto
```

`tenant_id` and `usage_id` travel as HTTP headers today. With gRPC they would become request fields,
which is why `ChatCall`, `EmbeddingCall` and `JobQuery` exist here and not in the Pydantic models.

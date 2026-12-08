# Build contexts, set in compose.yaml: this folder, api (the client's API definitions) and duel-workspace.

# The connector's whole filesystem; each client builds its module image from it without a network.
FROM python:3.12-slim AS connector
RUN pip install --no-cache-dir grpcio-tools==1.78.0 grpcio-health-checking==1.78.0
WORKDIR /duel
# The client's session API, which the connector calls to send packets.
COPY --from=api module/v1/session.proto api/module/v1/session.proto
COPY harness/connector.proto harness/connector.py ./
# Python stubs for both APIs, and module.pb: the API description the client reads.
RUN python -m grpc_tools.protoc -I. --python_out=. --grpc_python_out=. \
    --include_imports --descriptor_set_out=module.pb connector.proto api/module/v1/session.proto

# The client image, on the base that run.py builds from runtime/Dockerfile.
FROM agent-wow-workspace:local
# Codex, the agent that works in each client.
RUN npm install -g @openai/codex@0.169.0 && npm cache clean --force
# The agents' instructions and starting files.
COPY --from=duel-workspace --chown=node:node / /workspace/
# World-readable, so that user node can build the module image from it.
COPY --from=connector --chmod=755 / /opt/connector/
# The duel module the client starts at login; harness.py is the file each agent edits.
COPY --chown=node:node harness/module.yaml harness/compose.yaml harness/harness.py /workspace/modules/duel/
COPY --from=connector --chown=node:node /duel/module.pb /workspace/modules/duel/
# The base image keeps the client's source in /workspace/agent-wow; hide it from the workspace's git status.
RUN printf '/agent-wow/\n' >> .git/info/exclude
COPY --chmod=755 local-client /usr/local/bin/

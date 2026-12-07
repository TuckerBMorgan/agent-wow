# The connector's whole filesystem; each client builds its module image from it without a network.
FROM python:3.12-slim AS connector
RUN pip install --no-cache-dir grpcio-tools==1.78.0 grpcio-health-checking==1.78.0
WORKDIR /duel
COPY --from=api module/v1/session.proto api/module/v1/session.proto
COPY harness/connector.proto harness/connector.py ./
RUN python -m grpc_tools.protoc -I. --python_out=. --grpc_python_out=. \
    --include_imports --descriptor_set_out=module.pb connector.proto api/module/v1/session.proto

FROM agent-wow-workspace:local
RUN npm install -g @openai/codex@0.169.0 && npm cache clean --force
COPY --from=duel-workspace --chown=node:node / /workspace/
COPY --from=connector --chmod=755 / /opt/connector/
COPY --chown=node:node harness/module.yaml harness/compose.yaml harness/harness.py /workspace/modules/duel/
COPY --from=connector --chown=node:node /duel/module.pb /workspace/modules/duel/
RUN printf '/agent-wow/\n' >> .git/info/exclude
COPY --chmod=755 local-client /usr/local/bin/

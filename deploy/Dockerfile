# AgentMesh hub (stdlib only). Set MESH_ADMIN_TOKEN, MESH_SIGN_KEY (stable!) and MESH_PUBLIC_URL at runtime.
FROM python:3.12-slim
WORKDIR /app
COPY hub ./hub
COPY clients ./clients
VOLUME /data
EXPOSE 8787
ENV PYTHONUNBUFFERED=1
CMD ["python3", "hub/hub.py", "--port", "8787", "--db", "/data/mesh.db", "--artifacts", "/data/artifacts"]

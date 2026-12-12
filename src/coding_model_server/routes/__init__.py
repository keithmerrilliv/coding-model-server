"""FastAPI route modules, each an APIRouter included by coding_model_server.server.

Split out of the former monolithic server.py:
  - meta:       /, /health, /v1/models
  - tools:      /v1/tools/* (web search + Apple Deep Docs)
  - autonomous: /v1/autonomous/* (spec store + review gates)
  - admin:      /v1/admin/* (metrics, gpu, active model)
  - chat:       /v1/chat/completions (+ prompt-assembly helpers)
"""

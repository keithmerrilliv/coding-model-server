"""The orchestrator daemon, split by pipeline stage (DEV-1007).

Modules are layered: each imports only the ones below it
(common, core, then the stages), and orchestrator_daemon.py is the top.
A cross-module call goes through the module (``core._load_plan``),
so patching the defining module reaches every caller.
"""

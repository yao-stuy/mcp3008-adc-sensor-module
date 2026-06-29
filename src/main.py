"""
main.py — Module entry point
==============================
viam-server launches this file via run.sh.
Importing the model class registers it automatically through EasyResource.
Module.run_from_registry() discovers all imported models and starts the server.

If you add more models in the future, import them here.
"""

import asyncio
from viam.module.module import Module
from models.mcp3008 import MCP3008  # noqa: F401  (import triggers registration)

if __name__ == "__main__":
    asyncio.run(Module.run_from_registry())

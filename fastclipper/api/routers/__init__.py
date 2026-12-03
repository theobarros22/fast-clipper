"""Routers de domínio da API Fast Clipper."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType


def get_app_module() -> ModuleType:
    """Retorna o módulo `fastclipper.api.app` (evitando colisão com o objeto FastAPI `app` em `__init__.py`)."""
    mod = sys.modules.get("fastclipper.api.app")
    if mod is not None:
        return mod
    return importlib.import_module("fastclipper.api.app")

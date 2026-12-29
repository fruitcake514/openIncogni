"""OpenIncogni — a self-hosted, open-source privacy-request manager.

The Flask application lives in :mod:`openincogni.web`; import :func:`create_app`
from here so both ``wsgi.py`` and ``run.py`` share one entry point.
"""

from .web import create_app

__all__ = ['create_app', '__version__']
__version__ = '1.0.0'

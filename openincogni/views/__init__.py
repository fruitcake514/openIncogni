"""Web blueprints for OpenIncogni."""

from .automation import automation_bp
from .main import main_bp
from .settings import settings_bp

__all__ = ['main_bp', 'automation_bp', 'settings_bp']

"""WSGI entry point: ``gunicorn --workers 1 --threads 8 --bind 127.0.0.1:8000 wsgi:app``."""

from openincogni import create_app

app = create_app()

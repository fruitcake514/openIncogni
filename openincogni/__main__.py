"""Allow ``python -m openincogni`` to start the built-in development server."""

from __future__ import annotations


def main() -> None:
    from . import create_app

    app = create_app()
    app.run(
        host=app.config['HOST'],
        port=int(app.config['PORT']),
        debug=bool(app.config['DEBUG']),
        threaded=True,
        use_reloader=False,
    )


if __name__ == '__main__':
    main()

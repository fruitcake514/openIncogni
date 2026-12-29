#!/usr/bin/env python3
"""Start OpenIncogni with Flask's built-in threaded server.

Intended for local use and small self-hosted setups on a trusted network. For an
internet-facing deployment put it behind a TLS-terminating reverse proxy and run
``wsgi:app`` under a real WSGI server (see README.md).
"""

from openincogni import create_app


def main() -> None:
    app = create_app()
    host = app.config['HOST']
    port = int(app.config['PORT'])
    print(f'OpenIncogni listening on http://{host}:{port} (Ctrl+C to stop)')
    if host not in ('127.0.0.1', 'localhost', '::1'):
        print('Warning: the built-in server is exposed beyond localhost. Use a reverse proxy with TLS in production.')
    app.run(host=host, port=port, debug=bool(app.config['DEBUG']), threaded=True, use_reloader=False)


if __name__ == '__main__':
    main()

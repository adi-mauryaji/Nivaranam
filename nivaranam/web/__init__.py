"""FastAPI routes, and the built desk they serve.

May import `pipeline`, `store`, `ports`, FastAPI and pydantic. Not `adapters`:
a route that constructed an adapter would be a second composition root, and
`nivaranam check` would stop being the single answer to what the system is
configured to do.

`static/` is build output and is not in git. Its absence is handled rather
than crashed on: the API comes up either way and the desk address explains how
to build itself.
"""

from nivaranam.web.api import create_app

__all__ = ["create_app"]

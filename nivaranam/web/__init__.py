"""FastAPI routes and, from step 8, the approval page.

May import `pipeline`, `store`, `ports`, FastAPI and Jinja. Not `adapters`:
a route that constructed an adapter would be a second composition root, and
`nivaranam check` would stop being the single answer to what the system is
configured to do.
"""

from nivaranam.web.api import create_app

__all__ = ["create_app"]

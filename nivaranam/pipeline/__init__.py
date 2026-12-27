"""The stages and the worker loop.

May import `policy`, `ports` and `store`, and no third-party package at all.
That last part is deliberate and is checked by a test: the core of this
system renders replies, decides money and runs its queue with nothing
installed but psycopg underneath `store/`. Jinja lives in `web/`, where a
person is looking at a page; here `string.Template` is enough and cannot
evaluate anything.
"""

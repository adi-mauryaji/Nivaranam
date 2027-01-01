"""The import table from the blueprint, enforced by walking the source.

The table is the architecture. Without a test it is a diagram that slowly
stops being true: one `from nivaranam.policy import ...` inside `store/` and
the policy is no longer testable with nothing installed, which is the property
that lets M1 be taken before anything else exists.

This uses the standard `ast` module and needs no dependency, so it keeps
working in the one environment that matters -- a checkout with nothing
installed at all.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "nivaranam"

#: Who may import whom. The value is the set of *other first-party packages*
#: a module in that package may import, plus the third-party distributions it
#: may import. Standard library is always allowed.
ALLOWED: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "policy": (frozenset(), frozenset()),
    "ports": (frozenset(), frozenset({"pydantic"})),
    "store": (frozenset({"ports"}), frozenset({"psycopg"})),
    "pipeline": (frozenset({"policy", "ports", "store"}), frozenset()),
    # `pydantic` is a widening of the blueprint's table, recorded as ADR-038
    # rather than left silent -- the same treatment `web/` got below.
    #
    # The rule's purpose is to keep **vendor** code from leaking out of this
    # package, so that swapping a provider stays a one-line change. pydantic is
    # not a vendor library: `ports/` is built out of it, so every adapter here
    # already constructs pydantic models and already has it in its import
    # graph, just without naming it.
    #
    # What needs it is `single_pass`, which validates a document written by a
    # third party. The alternative is hand-written type and field checks in
    # the exact place where a mistake lets a model's own words through to a
    # money decision, which is the last place in this repository to prefer
    # home-made machinery.
    "adapters": (
        frozenset({"ports"}),
        frozenset({"psycopg", "httpx", "pydantic"}),
    ),
    # The blueprint's table gives `web/` no third-party column at all, which
    # cannot be right for a package whose job is FastAPI routes. Extended
    # here, and recorded as an ADR rather than left as a silent widening:
    # fastapi for the routes, and pydantic because a request model is a
    # FastAPI idiom and fastapi brings pydantic anyway -- the blueprint's own
    # dependency table says so.
    #
    # jinja2 was here for the server-rendered approval page and is now gone
    # from the project entirely (ADR-080). The page is compiled from
    # `frontend/` and served as a file, so the condition the blueprint put on
    # jinja2 -- that the approval page escapes HTML -- is met by React instead
    # and checked the same way, by a test.
    "web": (
        frozenset({"pipeline", "store", "ports"}),
        frozenset({"fastapi", "pydantic"}),
    ),
    # Phase 4's read-only door (blueprint ADR-6). Narrower than `web/` on
    # purpose: it answers about work that already happened, so it needs
    # `store` and nothing from `pipeline`. `mcp` is the SDK the blueprint's
    # dependency table named for this phase; `pydantic` types the answers,
    # which is how the SDK publishes an output schema. The package is
    # `mcp_door` rather than `mcp` so it cannot shadow that SDK -- its own
    # docstring has the error that taught us.
    #
    # Note what is absent: `httpx2` arrives in the environment as a dependency
    # of `mcp`, and ADR-064's rule is about this column -- no package of ours
    # imports a second HTTP client, and that stays true here.
    "mcp_door": (
        frozenset({"store", "ports"}),
        frozenset({"mcp", "pydantic"}),
    ),
    # The traffic generator. It writes the merchant's own records and puts
    # tickets through the same front door a webhook would, so it needs
    # `store` and nothing else from us.
    #
    # The rule that matters here is the one this row states by omission: no
    # other package names `storefront` in its own set, so nothing in the
    # system can import it. A pipeline that could reach its own traffic
    # generator could be shown passing tickets it had arranged to pass, and
    # then none of the reports mean anything. The dependency has to run one
    # way, and this table is where that is enforced rather than remembered.
    #
    # Three widenings, recorded here rather than left silent, all of them for
    # the showcase shop -- the surface a stranger touches in a demonstration.
    #
    # `httpx`, because a visitor pays through Razorpay's sandbox before the
    # shop books anything, and `storefront/till.py` is what talks to the
    # provider. It is not a second HTTP client in the sense ADR-064 forbids:
    # it is the same distribution `adapters/` already uses. It also cannot
    # reach the refund gateway, because this row still has no `adapters` and
    # no `ports`. Money goes out through one file and comes in through
    # another, and neither can see the other.
    #
    # `fastapi` and `pydantic`, because `storefront/web.py` serves that shop.
    # Serving it from `web/` was the obvious alternative and is the one thing
    # this table forbids outright: `web/` has no `storefront` in its set, and
    # putting one there would let the system reach its own traffic generator.
    # So the shop serves itself from inside the package it belongs to, and a
    # composition root mounts both apps on one port -- which is what
    # `cli.py`, already importing `run_storefront`, has always done.
    #
    # Note what this row still does not allow, and must not: nothing from
    # `policy`, `pipeline` or `adapters`. The shop can take a payment and
    # raise a ticket. It cannot decide anything about one.
    "storefront": (
        frozenset({"store"}),
        frozenset({"fastapi", "httpx", "pydantic"}),
    ),
}

#: The composition root: these may import everything, which is the whole
#: point of having them. `evaluate.py` is here because scoring a run means
#: holding an investigator, the policy and the store at once -- it belongs to
#: no one package, and the alternative was a sixth package that imported five
#: others, which is a composition root with a different name.
COMPOSITION_ROOT = frozenset(
    {"bootstrap.py", "cli.py", "evaluate.py", "__init__.py"}
)

#: Distributions every package may use, because they are not vendor code.
ALWAYS = frozenset({"nivaranam"})


def source_files() -> list[Path]:
    return sorted(p for p in PACKAGE.rglob("*.py") if "__pycache__" not in p.parts)


def imports_of(path: Path) -> set[tuple[str, int]]:
    """Every top-level distribution or first-party package this file imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[tuple[str, int]] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            # A relative import stays inside its own package, which the table
            # never forbids.
            if node.level == 0 and node.module is not None:
                found.add((node.module, node.lineno))

    return found


def test_the_package_map_is_the_one_the_blueprint_states() -> None:
    """Every package in the table exists, and every package is in the table."""
    on_disk = {p.name for p in PACKAGE.iterdir() if p.is_dir() and p.name != "__pycache__"}
    assert on_disk == set(ALLOWED), (
        f"on disk but not in the table: {sorted(on_disk - set(ALLOWED))}; "
        f"in the table but not on disk: {sorted(set(ALLOWED) - on_disk)}"
    )


@pytest.mark.parametrize("package", sorted(ALLOWED))
def test_a_package_imports_only_what_the_table_allows(package: str) -> None:
    first_party, third_party = ALLOWED[package]
    broken: list[str] = []

    for path in sorted((PACKAGE / package).rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        for module, line in sorted(imports_of(path)):
            head = module.split(".")[0]

            if head == "nivaranam":
                parts = module.split(".")
                if len(parts) < 2:
                    continue
                sibling = parts[1]
                if sibling == package or sibling in first_party:
                    continue
                if f"{sibling}.py" in COMPOSITION_ROOT:
                    broken.append(
                        f"{path.relative_to(ROOT)}:{line} imports the composition root "
                        f"({module})"
                    )
                    continue
                broken.append(
                    f"{path.relative_to(ROOT)}:{line} imports `{module}`, but {package}/ "
                    f"may only import {sorted(first_party) or 'the standard library'}"
                )
                continue

            if head in ALWAYS or head in third_party:
                continue
            if is_stdlib(head):
                continue

            broken.append(
                f"{path.relative_to(ROOT)}:{line} imports `{module}`, but {package}/ may only "
                f"use {sorted(third_party) or 'the standard library'}"
            )

    assert not broken, "\n" + "\n".join(broken)


def is_stdlib(name: str) -> bool:
    import sys

    return name in sys.stdlib_module_names


def test_the_composition_root_is_the_only_file_that_reads_the_environment() -> None:
    """Blueprint §4: one file reads env vars and profiles. Everything else is passed in.

    A second reader is how a setting ends up meaning two different things in
    the same process -- the thing `nivaranam check` exists to make impossible.
    """
    offenders: list[str] = []

    for path in source_files():
        if path.name in COMPOSITION_ROOT:
            continue
        text = path.read_text(encoding="utf-8")
        for marker in ("os.environ", "os.getenv", "getenv("):
            if marker in text:
                line = next(
                    i for i, l in enumerate(text.splitlines(), 1) if marker in l
                )
                offenders.append(f"{path.relative_to(ROOT)}:{line} reads the environment")
                break

    assert not offenders, "\n" + "\n".join(offenders)

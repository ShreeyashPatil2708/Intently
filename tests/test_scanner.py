"""Scanner behaviour, pinned against the two sample fixtures.

The scanner's job is to report facts with citations and to interpret nothing.
These tests therefore check *what* it found and *where*, not what it concluded.
"""

from __future__ import annotations

import pytest

from intently.agents.scanner import _routes_from, scan


@pytest.fixture(scope="module")
def shop():
    return scan("sample-apps/shop")


@pytest.fixture(scope="module")
def blog():
    return scan("sample-apps/blog")


# --------------------------------------------------------------------- shop


def test_shop_stack(shop):
    assert "FastAPI" in shop.frameworks
    assert shop.databases == ["postgres"]
    assert shop.has_dockerfile
    assert shop.listens_on_port == 8080
    assert shop.has_migrations


def test_shop_finds_the_routes_that_signal_commerce(shop):
    paths = set(shop.route_paths())
    assert {"/checkout", "/orders", "/cart", "/refunds"} <= paths


def test_shop_finds_the_payment_dependency(shop):
    assert "razorpay" in shop.dependency_names()


def test_shop_env_vars_come_from_dotenv_and_source(shop):
    assert "DATABASE_URL" in shop.env_vars
    assert "RAZORPAY_KEY_SECRET" in shop.env_vars


def test_every_route_carries_a_citation(shop):
    """A route we cannot point at is a guess, not a finding."""
    for route in shop.routes:
        assert route.evidence is not None
        assert route.evidence.file
        assert route.evidence.line and route.evidence.line > 0


def test_every_dependency_carries_a_citation(shop):
    for dep in shop.dependencies:
        assert dep.evidence is not None and dep.evidence.file


# --------------------------------------------------------------------- blog


def test_blog_is_a_static_frontend(blog):
    assert "React" in blog.frameworks
    assert "Vite" in blog.frameworks
    assert blog.databases == []
    assert not blog.has_dockerfile
    assert blog.build_output_dir == "dist"


def test_blog_react_router_paths_are_found(blog):
    assert {"/", "/about", "/posts/:slug"} <= set(blog.route_paths())


# ------------------------------------------------------------- regressions


def test_pathlib_calls_are_not_mistaken_for_django_routes():
    """`Path("x.md")` must not be reported as an HTTP route.

    Django's path() is indistinguishable from pathlib.Path() by regex, so the
    Django pattern is scoped to urls.py. This caught two false positives on a
    real repository.
    """
    source = 'notes = Path("release-notes.md")\np = path("./")\n'
    assert _routes_from(source, "scripts/prepare_release.py") == []

    found = _routes_from('urlpatterns = [path("checkout/", view)]', "shop/urls.py")
    assert [r.path for r in found] == ["/checkout"]


def test_skipped_directories_are_not_scanned(tmp_path):
    """node_modules and friends would otherwise dominate every signal."""
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text(
        'app.get("/should-not-appear", h)'
    )
    (tmp_path / "server.js").write_text('app.get("/real", h)')

    result = scan(str(tmp_path))
    assert result.route_paths() == ["/real"]


def test_local_path_that_does_not_exist_raises():
    with pytest.raises(FileNotFoundError):
        scan("sample-apps/does-not-exist")

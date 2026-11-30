import pytest


@pytest.fixture(autouse=True)
def isolate_github_budget_cache(monkeypatch, tmp_path):
    # Some collector tests stub gh but use the real cache writer. Neither that
    # writer nor a subprocess it spawns may touch the operator's shared cache.
    monkeypatch.setenv("GH_BUDGET_CACHE", str(tmp_path / "gh-graphql-cache"))
    monkeypatch.setenv("GH_BUDGET_REMAINING", "")
    monkeypatch.delenv("GH_BUDGET_NOW", raising=False)
    monkeypatch.delenv("GH_BUDGET_DISABLE", raising=False)

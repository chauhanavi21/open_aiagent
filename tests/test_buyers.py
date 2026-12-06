from datetime import datetime
import json
import sqlite3

import pytest

from agentforge.buyer_import import import_pilot
from agentforge.buyers import BuyerResearch, BuyerSearchFailed, now
from agentforge.config import Config
from test_saved_runs_api import request, running_server


PRODUCT = {"name": "Moon Runner", "offer": "A browser game with three tracks.",
           "query": "buy existing browser game", "demo_url": "https://games.example/play"}


def evidence(**changes):
    return {"title": "Buy existing browser game", "description": "Looking to buy existing browser games.",
            "source": "Example", "url": "https://buyer.example/offer", "kind": "purchase", "budget": "",
            "status": "open", "posted_at": now() - 400, "checked_at": now(), "origin": "marketplace", **changes}


def test_review_trains_once_searches_remember_observations_and_outcomes_are_separate(tmp_path):
    path = tmp_path / "buyers.sqlite3"
    observations = [evidence(), evidence()]
    store = BuyerResearch(path, marketplace=lambda _: observations)
    product = store.add_product(PRODUCT)["id"]
    request_id = "a" * 32
    assert store.search({"product_id": product, "request_id": request_id})["result_count"] == 1
    assert store.search({"product_id": product, "request_id": request_id})["result_count"] == 1

    lead = store.leads(product)["candidates"][0]["id"]
    with pytest.raises(ValueError, match="Mark this buyer"):
        store.draft({"lead_id": lead})
    store.review({"lead_id": lead, "decision": "fit", "reason": "Requested this kind of game"})
    assert store.overview()["model"]["trained_at"] is None
    assert "buying the existing build" in store.draft({"lead_id": lead})["body"]

    poor_fit = store.add_evidence({**evidence(url="https://buyer.example/custom", kind="custom"),
                                   "product_id": product})["id"]
    store.review({"lead_id": poor_fit, "decision": "reject"})
    model = store.overview()["model"]
    assert model["labels"] == 2 and model["trained_at"] is not None
    with sqlite3.connect(path) as db:
        before = db.execute("SELECT fingerprint,coefficients FROM buyer_model").fetchone()
    store.outcome({"lead_id": lead, "stage": "replied"})
    store.outcome({"lead_id": lead, "stage": "replied"})
    observations[:] = [evidence(description="Updated marketplace details.")]
    store.search({"product_id": product})
    reopened = BuyerResearch(path)
    assert reopened.overview()["observation_count"] == 2
    assert reopened.overview()["model"] == model
    assert reopened.leads(product)["candidates"][0]["outcome"] == "replied"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT fingerprint,coefficients FROM buyer_model").fetchone() == before
        assert db.execute("SELECT COUNT(*) FROM buyer_outcomes").fetchone() == (1,)
        assert db.execute("SELECT COUNT(DISTINCT evidence) FROM buyer_observations").fetchone() == (2,)


def test_failed_search_saved_and_user_evidence_preserved(tmp_path):
    def failed(_):
        raise BuyerSearchFailed("source unavailable")

    store = BuyerResearch(tmp_path / "buyers.sqlite3", marketplace=failed)
    product = store.add_product(PRODUCT)["id"]
    with pytest.raises(BuyerSearchFailed):
        store.search({"product_id": product})
    assert store.leads(product)["searches"][0]["status"] == "failed"
    lead = store.add_evidence({**evidence(description="Verified owner notes"), "product_id": product})["id"]
    store.review({"lead_id": lead, "decision": "fit"})
    store.review({"lead_id": lead, "decision": "reject"}, provenance="pilot")
    store.marketplace = lambda _: [evidence(description="Scraped content")]
    store.search({"product_id": product})
    item = store.leads(product)["candidates"][0]
    assert item["description"] == "Verified owner notes" and item["label"] == 1


def test_buyer_http_routes_require_auth_and_validate_review(tmp_path):
    options = Config(data_dir=str(tmp_path / "data"), workspace_dir=str(tmp_path / "work"), port=0)
    with running_server(options) as (_, base):
        assert request(base, "/buyers", token=None)[0] == 401
        assert request(base, "/buyers/products", PRODUCT, token=None)[0] == 401
        status, result = request(base, "/buyers/products", PRODUCT)
        assert status == 200
        assert request(base, "/buyers/" + result["id"])[1]["product"]["name"] == PRODUCT["name"]
        assert request(base, "/buyers/review", {"lead_id": "a" * 24, "decision": "skip"})[0] == 400
        assert request(base, "/buyers/review", {"lead_id": "a" * 24, "decision": "fit"})[0] == 404
        assert request(base, "/buyers/products", {**PRODUCT, "demo_url": "javascript:alert(1)"})[0] == 400


def test_pilot_import_preserves_posted_calendar_date(tmp_path):
    (tmp_path / "products.csv").write_text("Product,Marketplace query\nMoon Runner,buy browser game\n")
    pilot = {"qualification": {"leads": [{
        "product": "Moon Runner", "deal": "Purchase", "buyer": "Example",
        "when": "2025-11-30", "checkedAt": "2025-12-06T12:00:00+00:00",
        "url": "https://buyer.example/offer", "evidence": [{"excerpt": "Purchasing games"}],
        "facts": "Browser game", "gaps": "Open status unknown", "decision": "Recheck",
    }]}}
    (tmp_path / "results.json").write_text(json.dumps(pilot))
    store = BuyerResearch(tmp_path / "buyers.sqlite3")
    import_pilot(store, tmp_path)
    product = store.overview()["products"][0]
    posted_at = store.leads(product["id"])["candidates"][0]["posted_at"]
    assert datetime.fromtimestamp(posted_at).date().isoformat() == "2025-11-30"

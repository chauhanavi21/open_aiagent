"""Local buyer research, evidence history and owner-supervised learning."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlencode, urlparse
from urllib.request import Request
from uuid import uuid4

from .buyer_model import fit, priority, signals
from .netutil import NetworkError, send

MARKETPLACE = "https://www.freelancer.com/api/projects/0.1/projects/active/"
MAX_CANDIDATES = 30
OUTCOMES = ("contacted", "replied", "demo", "offer", "paid", "declined")
KINDS = {"purchase", "license", "sponsorship", "royalty", "custom", "unclear"}
STATES = {"open", "intake", "unconfirmed", "closed"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS buyer_products (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, offer TEXT NOT NULL, query TEXT NOT NULL, demo_url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS buyer_searches (
 id TEXT PRIMARY KEY, product_id TEXT NOT NULL REFERENCES buyer_products(id), query TEXT NOT NULL,
 started_at INTEGER NOT NULL, finished_at INTEGER, status TEXT NOT NULL, result_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS buyer_leads (
 id TEXT PRIMARY KEY, product_id TEXT NOT NULL REFERENCES buyer_products(id), url TEXT NOT NULL,
 evidence TEXT NOT NULL, UNIQUE(product_id, url)
);
CREATE TABLE IF NOT EXISTS buyer_observations (
 search_id TEXT NOT NULL REFERENCES buyer_searches(id), lead_id TEXT NOT NULL REFERENCES buyer_leads(id),
 evidence TEXT NOT NULL, PRIMARY KEY(search_id, lead_id)
);
CREATE TABLE IF NOT EXISTS buyer_reviews (
 lead_id TEXT PRIMARY KEY REFERENCES buyer_leads(id), label INTEGER NOT NULL CHECK(label IN (0,1)),
 reason TEXT NOT NULL, provenance TEXT NOT NULL, features TEXT NOT NULL, at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS buyer_outcomes (
 id TEXT PRIMARY KEY, lead_id TEXT NOT NULL REFERENCES buyer_leads(id), stage TEXT NOT NULL,
 note TEXT NOT NULL, at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS buyer_model (
 id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL, coefficients TEXT, trained_at INTEGER
);
"""


class UnknownBuyerRecord(LookupError):
    pass


class BuyerSearchFailed(RuntimeError):
    pass


def text(value, limit, *, required=False):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError("Invalid buyer research field.")
    return value.strip()


def url(value, *, required=False):
    value = text(value, 600, required=required)
    if value:
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or re.search(r"\s", value):
            raise ValueError("Use a valid HTTPS link.")
    return value


def now():
    return int(time.time())


def encode(value):
    return json.dumps(value, separators=(",", ":"))


def _read_market(query):
    options = {"query": query, "limit": MAX_CANDIDATES, "sort_field": "relevance", "full_description": "true"}
    request = Request(MARKETPLACE + "?" + urlencode(options), headers={"User-Agent": "AgentForge buyer research", "Accept": "application/json"})
    try:
        projects = json.loads(send(request, 12, 3_000_000))["result"]["projects"]
        if not isinstance(projects, list):
            raise ValueError("invalid projects")
    except (NetworkError, ValueError, KeyError, TypeError) as exc:
        raise BuyerSearchFailed("Freelancer search was unavailable. The attempt was saved.") from exc
    records = []
    observed_at = now()
    for project in projects[:MAX_CANDIDATES]:
        if not isinstance(project, dict):
            continue
        slug = project.get("seo_url")
        if not isinstance(slug, str) or not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9-]+", slug):
            continue
        title = project.get("title") or ""
        if not isinstance(title, str) or not title.strip():
            continue
        description = project.get("description") or project.get("preview_description") or ""
        budget, currency = project.get("budget"), project.get("currency")
        budget = budget if isinstance(budget, dict) else {}
        currency = currency if isinstance(currency, dict) else {}
        lo, hi, code = budget.get("minimum"), budget.get("maximum"), currency.get("code")
        amount = f"{code} {lo:g}–{hi:g}" if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and isinstance(code, str) and re.fullmatch(r"[A-Z]{3}", code) else ""
        if amount and project.get("type") == "hourly":
            amount += "/hr"
        posted_at = project.get("time_submitted")
        records.append({"title": title.strip()[:220], "description": str(description)[:6000],
                        "url": "https://www.freelancer.com/projects/" + slug,
                        "source": "Freelancer", "kind": "", "budget": amount, "origin": "marketplace",
                        "status": "open" if project.get("status") == "active" else "unconfirmed",
                        "posted_at": posted_at if isinstance(posted_at, int) and 0 < posted_at <= observed_at else None,
                        "checked_at": observed_at})
    return records


class BuyerResearch:
    def __init__(self, path, marketplace=_read_market):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.marketplace = marketplace
        with self.connection() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _record(db, table, key):
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{24}", key):
            raise UnknownBuyerRecord("Buyer record not found.")
        sql = {"buyer_products": "SELECT * FROM buyer_products WHERE id=?",
               "buyer_leads": "SELECT * FROM buyer_leads WHERE id=?"}[table]
        row = db.execute(sql, (key,)).fetchone()
        if row is None:
            raise UnknownBuyerRecord("Buyer record not found.")
        return dict(row)

    def add_product(self, data):
        values = [text(data.get(k, ""), limit, required=True) for k, limit in (("name", 120), ("offer", 600), ("query", 200))]
        demo = url(data.get("demo_url", ""))
        key = hashlib.sha256(values[0].casefold().encode()).hexdigest()[:24]
        with self.connection(write=True) as db:
            db.execute("""INSERT INTO buyer_products VALUES(?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET name=excluded.name,offer=excluded.offer,
                       query=excluded.query,demo_url=excluded.demo_url""", (key, *values, demo))
        return {"id": key}

    @staticmethod
    def _save_evidence(db, product_id, evidence):
        link = evidence["url"]
        key = hashlib.sha256((product_id + "\0" + link).encode()).hexdigest()[:24]
        stored = db.execute("SELECT evidence FROM buyer_leads WHERE id=?", (key,)).fetchone()
        if stored and evidence.get("origin") == "marketplace":
            previous = json.loads(stored["evidence"])
            if previous.get("kind"):
                evidence = {**evidence, **{field: previous[field] for field in ("title", "description", "source", "kind")}}
        db.execute("""INSERT INTO buyer_leads VALUES(?,?,?,?) ON CONFLICT(id)
                   DO UPDATE SET evidence=excluded.evidence
                   WHERE json_extract(excluded.evidence, '$.checked_at') >= json_extract(buyer_leads.evidence, '$.checked_at')""",
                   (key, product_id, link, encode(evidence)))
        return key

    def add_evidence(self, data, *, observed_at=None):
        kind, status = data.get("kind"), data.get("status")
        if not isinstance(kind, str) or kind not in KINDS or not isinstance(status, str) or status not in STATES:
            raise ValueError("Select a buyer agreement and source status.")
        checked = now() if observed_at is None else observed_at
        posted = data.get("posted_at")
        if posted is not None and (type(posted) is not int or not 0 < posted <= checked):
            raise ValueError("Use a valid date when the buyer posted.")
        evidence = {k: text(data.get(k, ""), bound, required=k != "budget")
                    for k, bound in (("title", 220), ("description", 6000), ("source", 120), ("budget", 100))}
        evidence.update(kind=kind, status=status, posted_at=posted, checked_at=checked, origin="reviewed_source",
                        url=url(data.get("url", ""), required=True))
        with self.connection(write=True) as db:
            product = self._record(db, "buyer_products", data.get("product_id"))
            key = self._save_evidence(db, product["id"], evidence)
        return {"id": key}

    def search(self, data):
        product_id = data.get("product_id")
        request_id = text(data.get("request_id", ""), 32) or uuid4().hex
        if not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ValueError("Invalid search request ID.")
        with self.connection(write=True) as db:
            product = self._record(db, "buyer_products", product_id)
            existing = db.execute("SELECT * FROM buyer_searches WHERE id=?", (request_id,)).fetchone()
            if existing:
                if existing["product_id"] != product_id:
                    raise ValueError("Search request ID was used for another product.")
                return dict(existing)
            db.execute("INSERT INTO buyer_searches(id,product_id,query,started_at,status) VALUES(?,?,?,?,?)",
                       (request_id, product_id, product["query"], now(), "running"))
        try:
            matches = self.marketplace(product["query"])
        except BuyerSearchFailed:
            with self.connection(write=True) as db:
                db.execute("UPDATE buyer_searches SET status='failed', finished_at=? WHERE id=?", (now(), request_id))
            raise
        with self.connection(write=True) as db:
            observed = set()
            for evidence in matches:
                lead = self._save_evidence(db, product_id, evidence)
                if lead not in observed:
                    db.execute("INSERT INTO buyer_observations VALUES(?,?,?)", (request_id, lead, encode(evidence)))
                    observed.add(lead)
            db.execute("UPDATE buyer_searches SET status='done',finished_at=?,result_count=? WHERE id=?",
                       (now(), len(observed), request_id))
            self._train(db)
        return {"id": request_id, "status": "done", "result_count": len(observed)}

    def review(self, data, *, provenance="owner"):
        decision = data.get("decision")
        if decision not in ("fit", "reject"):
            raise ValueError("Choose fit or reject.")
        reason = text(data.get("reason", ""), 500)
        with self.connection(write=True) as db:
            row = self._record(db, "buyer_leads", data.get("lead_id"))
            if provenance == "pilot" and db.execute("SELECT 1 FROM buyer_reviews WHERE lead_id=?", (row["id"],)).fetchone():
                return
            product = self._record(db, "buyer_products", row["product_id"])
            evidence = json.loads(row["evidence"])
            db.execute("INSERT OR REPLACE INTO buyer_reviews VALUES(?,?,?,?,?,?)",
                       (row["id"], int(decision == "fit"), reason, provenance, encode(signals(product, evidence)), now()))
            self._train(db)

    def outcome(self, data):
        stage = data.get("stage")
        if stage not in OUTCOMES:
            raise ValueError("Select a valid outreach outcome.")
        note = text(data.get("note", ""), 500)
        with self.connection(write=True) as db:
            row = self._record(db, "buyer_leads", data.get("lead_id"))
            last = db.execute("SELECT stage,note FROM buyer_outcomes WHERE lead_id=? ORDER BY rowid DESC LIMIT 1", (row["id"],)).fetchone()
            if not last or (last["stage"], last["note"]) != (stage, note):
                db.execute("INSERT INTO buyer_outcomes VALUES(?,?,?,?,?)", (uuid4().hex, row["id"], stage, note, now()))

    @staticmethod
    def _train(db):
        reviews = [tuple(r) for r in db.execute("SELECT lead_id,label,features FROM buyer_reviews ORDER BY lead_id")]
        fingerprint = hashlib.sha256(encode(reviews).encode()).hexdigest()
        previous = db.execute("SELECT fingerprint FROM buyer_model WHERE id=1").fetchone()
        if previous and previous["fingerprint"] == fingerprint:
            return
        weights = fit([(json.loads(features), label) for _, label, features in reviews])
        db.execute("INSERT OR REPLACE INTO buyer_model VALUES(1,?,?,?)",
                   (fingerprint, encode(weights) if weights else None, now() if weights else None))

    def overview(self):
        with self.connection() as db:
            products = [dict(r) for r in db.execute("SELECT * FROM buyer_products ORDER BY name COLLATE NOCASE")]
            model = db.execute("SELECT trained_at FROM buyer_model WHERE id=1").fetchone()
            total, positive, pilot = db.execute("""SELECT COUNT(*),COALESCE(SUM(label),0),
                COALESCE(SUM(provenance='pilot'),0) FROM buyer_reviews""").fetchone()
            counts = db.execute("SELECT COUNT(*),(SELECT COUNT(*) FROM buyer_observations) FROM buyer_searches").fetchone()
            return {"products": products, "search_count": counts[0], "observation_count": counts[1],
                    "model": {"labels": total, "positive": positive, "negative": total - positive,
                              "pilot_labels": pilot, "trained_at": model["trained_at"] if model else None}}

    def leads(self, product_id):
        with self.connection() as db:
            product = self._record(db, "buyer_products", product_id)
            model = db.execute("SELECT coefficients FROM buyer_model WHERE id=1").fetchone()
            coefficients = json.loads(model["coefficients"]) if model and model["coefficients"] else None
            candidates = []
            for row in db.execute("""SELECT l.*,r.label,r.reason,r.provenance,
                (SELECT stage FROM buyer_outcomes o WHERE o.lead_id=l.id ORDER BY o.rowid DESC LIMIT 1) outcome
                FROM buyer_leads l LEFT JOIN buyer_reviews r ON r.lead_id=l.id WHERE l.product_id=?""", (product_id,)):
                evidence = json.loads(row["evidence"])
                features = signals(product, evidence)
                score = priority(features, coefficients, evidence.get("posted_at"), now())
                candidates.append({**evidence, "id": row["id"], "priority": score,
                                   "direct_signal": bool(features[0]), "custom_signal": bool(features[1]),
                                   "label": row["label"], "reason": row["reason"], "provenance": row["provenance"], "outcome": row["outcome"]})
            candidates.sort(key=lambda lead: (lead["label"] == 0, not lead["direct_signal"], -lead["priority"], -lead["checked_at"]))
            searches = [dict(r) for r in db.execute("SELECT * FROM buyer_searches WHERE product_id=? ORDER BY rowid DESC LIMIT 15", (product_id,))]
            for search in searches:
                if search["status"] == "running" and now() - search["started_at"] > 120:
                    search["status"] = "interrupted"
            return {"product": product, "candidates": candidates[:100], "searches": searches}

    def draft(self, data):
        with self.connection() as db:
            row = self._record(db, "buyer_leads", data.get("lead_id"))
            reviewed = db.execute("SELECT label,provenance FROM buyer_reviews WHERE lead_id=?", (row["id"],)).fetchone()
            evidence = json.loads(row["evidence"])
            product = self._record(db, "buyer_products", row["product_id"])
        if not reviewed or reviewed["label"] != 1 or reviewed["provenance"] != "owner":
            raise ValueError("Mark this buyer as a fit before drafting.")
        if not product["demo_url"] or evidence["status"] not in {"open", "intake"}:
            raise ValueError("A playable or working demo and an open buyer source are needed to draft.")
        if now() - evidence["checked_at"] > 7 * 86_400:
            raise ValueError("Recheck the buyer source before drafting. The evidence is more than seven days old.")
        if not signals(product, evidence)[0] or signals(product, evidence)[1]:
            raise ValueError("The source still needs evidence that this buyer pays for existing products.")
        ask = {"sponsorship": "Would you consider it for paid branding or timed site exclusivity?",
               "license": "Would you consider buying a license for the existing build?",
               "purchase": "Would you consider buying the existing build and its source code?"}
        body = (f"Hi,\n\nI built {product['name']}. {product['offer']}\n\n"
                f"{ask.get(evidence['kind'], 'Would you consider paying to license or purchase the existing build?')} "
                f"I'd be happy to discuss what fits your process.\n\n{product['demo_url']}")
        return {"subject": f"{product['name']} for {evidence['source']}", "body": body}

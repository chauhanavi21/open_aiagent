"""Imports the local AgentForge buyer pilot without treating its labels as owner reviews."""

from __future__ import annotations

import csv
from datetime import datetime
import json
from pathlib import Path
import re


def import_pilot(research, folder):
    folder = Path(folder)
    with (folder / "products.csv").open(encoding="utf-8-sig", newline="") as handle:
        products = list(csv.DictReader(handle))
    pilot = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    leads = pilot["qualification"]["leads"]
    demos = {lead["product"]: lead["demo"] for lead in leads if lead.get("demo")}
    keys = {p["name"].casefold(): p["id"] for p in research.overview()["products"]}
    for row in products:
        name = row["Product"]
        if name.casefold() not in keys:
            product = research.add_product({"name": name, "query": row["Marketplace query"],
                                            "offer": row.get("Offer") or "I can show you the current build.",
                                            "demo_url": demos.get(name, "")})
            keys[name.casefold()] = product["id"]

    for lead in leads:
        deal = lead["deal"].casefold()
        kind = ("royalty" if "royalty" in deal else "sponsorship" if "sponsorship" in deal else
                "purchase" if "purchase" in deal or "acquisition" in deal else
                "license" if "license" in deal else "custom" if "custom" in deal else "unclear")
        status = ("intake" if lead["when"].startswith("Live intake") else
                  "open" if "displays open" in lead["when"] else "unconfirmed")
        checked = int(datetime.fromisoformat(lead["checkedAt"]).timestamp())
        match = re.match(r"^\d{4}-\d{2}-\d{2}", lead["when"])
        # The pilot provides a date without a time, like Company Map's date field.
        posted = int(datetime.fromisoformat(match[0]).timestamp()) if match else None
        excerpt = "\n".join(v["excerpt"] for v in lead["evidence"])
        record = research.add_evidence({
            "product_id": keys[lead["product"].casefold()],
            "source": lead["buyer"], "title": lead["buyer"] + " · " + lead["deal"],
            "url": lead["url"], "kind": kind, "status": status, "posted_at": posted,
            "description": f"Buyer evidence\n{excerpt}\n\nProduct fit\n{lead['facts']}\n\nGaps\n{lead['gaps']}",
        }, observed_at=checked)
        decision = lead["decision"]
        if lead.get("verified") and (decision in ("Draft for review", "Prepare demo") or decision.startswith("Skip")):
            research.review({"lead_id": record["id"], "decision": "reject" if decision.startswith("Skip") else "fit",
                             "reason": lead["gaps"][:500]}, provenance="pilot")
    return {"products_in_file": len(products), "evidence_in_file": len(leads), **research.overview()["model"]}

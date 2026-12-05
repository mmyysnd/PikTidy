"""Refine the v2 inbox using saved metadata, without touching cloud files."""
from __future__ import annotations

import copy

from .domain import code_key, normalize_work
from .integrations.releases import fanza_catalog_identity


REPAIR_ID = "inbox_catalog_identity_v1"


def _merge_candidates(preferred, additional):
    result = [dict(row) for row in preferred]
    for candidate in additional:
        existing = next((row for row in result if row.get("id") == candidate.get("id")), None)
        if existing is None:
            result.append(dict(candidate))
        else:
            for key, value in candidate.items():
                if existing.get(key) is None and value is not None:
                    existing[key] = value
    return result


def repair_inbox(store, settings, subscriptions):
    """Run once under the application's instance lock, preserving old row IDs."""
    previous = store.get("meta", REPAIR_ID)
    if previous:
        return previous
    config = settings.read(network=False)
    report = {"corrected_codes": 0, "merged_updates": 0, "sources_added": 0}
    with store.transaction() as conn:
        if previous := store.get("meta", REPAIR_ID, conn=conn):
            return previous
        rules = {row["id"]: row for row in store.all("subscriptions", conn)}
        items = [row for row in store.all("updates", conn) if not row.get("merged_into")]
        originals = {row["id"]: copy.deepcopy(row) for row in items}
        corrected = []
        for item in items:
            for identifier in item.get("subscription_ids", []):
                if rule := rules.get(identifier):
                    before = len(item.get("source_subscriptions", []))
                    subscriptions._remember_source(item, rule)
                    report["sources_added"] += len(item.get("source_subscriptions", [])) - before
            work = item.get("work") or {}
            if work.get("category") != "av" or not str(work.get("code") or "").startswith("TK"):
                continue
            if work.get("provider_id") != "metatube" and not any(
                rules.get(identifier, {}).get("provider") == "metatube" for identifier in item.get("subscription_ids", [])
            ):
                continue
            identity = fanza_catalog_identity({"number": work["code"], "title": work.get("source_title") or work.get("title"),
                                               "id": work.get("metadata_id") or item["id"]})
            if not identity or not identity["bundled"] or identity["code"] == work["code"]:
                continue
            store.save("inbox_repair_backup", item["id"], {"repair": REPAIR_ID, "original": originals[item["id"]]}, conn)
            item["work"] = normalize_work({**work, "code": identity["code"], "title": identity["title"],
                                           "source_title": identity["source_title"][:400], "provider_id": "metatube"}, config)
            item["title"] = item["work"]["title"]
            item["item_key"] = "av:" + code_key(identity["code"])
            if not item.get("search_query") and not item.get("candidates"):
                item["next_search_at"] = subscriptions.clock()
            sources = item.setdefault("source_identities", [])
            if identity not in sources:
                sources.append(identity)
            corrected.append(item)
            report["corrected_codes"] += 1
        for item in corrected:
            canonical = next((row for row in items if row["id"] != item["id"] and not row.get("merged_into")
                              and row.get("item_key") == item["item_key"]), None)
            if canonical is None:
                continue
            if not store.get("inbox_repair_backup", canonical["id"], conn=conn):
                store.save("inbox_repair_backup", canonical["id"], {"repair": REPAIR_ID,
                           "original": originals[canonical["id"]]}, conn)
            canonical["candidates"] = _merge_candidates(canonical.get("candidates", []), item.get("candidates", []))
            canonical["subscription_ids"] = list(dict.fromkeys([*canonical.get("subscription_ids", []), *item.get("subscription_ids", [])]))
            for field in ("source_subscriptions", "source_identities"):
                values = canonical.setdefault(field, [])
                for value in item.get(field, []):
                    if value not in values:
                        values.append(value)
            orders = canonical.setdefault("orders", [])
            incoming_orders = list(item.get("orders", []))
            if item.get("task_id") and not any(order.get("task_id") == item["task_id"] for order in incoming_orders):
                incoming_orders.append({"task_id": item["task_id"], "candidate_id": item.get("selected_candidate_id")})
            for order in incoming_orders:
                if not any(existing.get("task_id") == order.get("task_id") for existing in orders):
                    orders.append(order)
            if canonical.get("state") not in {"owned", "ignored"}:
                if item.get("state") in {"owned", "ignored"}:
                    canonical["state"] = item["state"]
                elif orders:
                    canonical["state"] = "queued"
                else:
                    canonical["state"] = "ready" if canonical.get("candidates") else "waiting_candidates"
            for field in ("search_query", "search_queries", "search_message", "last_search_at"):
                if not canonical.get(field) and item.get(field):
                    canonical[field] = item[field]
            canonical.setdefault("merged_update_ids", []).append(item["id"])
            item.update(merged_into=canonical["id"], state="merged")
            report["merged_updates"] += 1
        for item in items:
            store.save("updates", item["id"], item, conn)
        store.save("meta", REPAIR_ID, report, conn)
    return report

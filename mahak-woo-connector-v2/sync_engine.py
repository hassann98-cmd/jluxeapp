"""Selective sync engine: only enabled products are created/updated on WooCommerce."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import storage
from woo_client import WooClient, WooError


def compute_woo_price(mahak_price: float, sync_cfg: Dict[str, Any]) -> int:
    price = max(0.0, float(mahak_price or 0.0))
    if sync_cfg.get("divide_by_10", True):
        price = price / 10.0
    pct = float(sync_cfg.get("price_percent") or 0.0)
    if pct != 0.0:
        price = price * (1.0 + pct / 100.0)
    round_to = int(sync_cfg.get("round_to") or 0)
    if round_to > 1 and price > 0:
        price = round(price / round_to) * round_to
    return max(0, int(round(price)))


def compute_woo_stock(mahak_stock: float) -> int:
    val = float(mahak_stock or 0.0)
    if val <= 0:
        return 0
    return int(math.floor(val))


def build_sync_plan(
    cfg: Dict[str, Any],
    codes: Optional[List[str]] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Build exact diff plan ONLY for products where publish_enabled = 1."""
    sync_cfg = cfg.get("sync", {})
    enabled_rows = storage.get_enabled_products(codes=codes)

    to_create: List[Dict[str, Any]] = []
    to_update_products: List[Dict[str, Any]] = []
    to_update_variations: List[Dict[str, Any]] = []
    skipped_unchanged = 0
    skipped_no_create = 0

    min_stock = int(sync_cfg.get("min_stock_for_instock") or 1)
    sync_price = bool(sync_cfg.get("sync_price", True))
    sync_stock = bool(sync_cfg.get("sync_stock", True))
    create_new = bool(sync_cfg.get("create_new_products", True))
    new_status = sync_cfg.get("default_new_status", "draft")
    if new_status not in ("draft", "publish"):
        new_status = "draft"

    for row in enabled_rows:
        target_price = compute_woo_price(row["mahak_price"], sync_cfg)
        target_stock = compute_woo_stock(row["mahak_stock"])
        stock_status = "instock" if target_stock >= min_stock else "outofstock"
        title = (row.get("custom_title") or row.get("name") or row["mahak_code"]).strip()
        sku = (row.get("woo_sku") or row.get("mahak_code") or "").strip()

        woo_pid = row.get("woo_product_id")
        woo_vid = row.get("woo_variation_id")

        if not woo_pid:
            if not create_new:
                skipped_no_create += 1
                continue
            payload: Dict[str, Any] = {
                "name": title,
                "type": "simple",
                "status": new_status,
                "sku": sku,
                "regular_price": str(target_price) if target_price > 0 else "",
                "manage_stock": True,
                "stock_quantity": target_stock,
                "stock_status": stock_status,
            }
            to_create.append(
                {
                    "mahak_code": row["mahak_code"],
                    "name": title,
                    "sku": sku,
                    "target_price": target_price,
                    "target_stock": target_stock,
                    "status": new_status,
                    "payload": payload,
                }
            )
            continue

        # Already linked -> check diff unless force=True
        price_changed = sync_price and (
            row.get("last_synced_price") is None or int(round(row["last_synced_price"])) != target_price
        )
        stock_changed = sync_stock and (
            row.get("last_synced_stock") is None or int(row["last_synced_stock"]) != target_stock
        )
        if not force and not price_changed and not stock_changed:
            skipped_unchanged += 1
            continue

        update_payload: Dict[str, Any] = {"id": int(woo_vid or woo_pid)}
        if sync_price and target_price > 0:
            update_payload["regular_price"] = str(target_price)
        if sync_stock:
            update_payload["manage_stock"] = True
            update_payload["stock_quantity"] = target_stock
            update_payload["stock_status"] = stock_status
        if not woo_vid and sync_cfg.get("sync_name_on_update", False):
            update_payload["name"] = title

        entry = {
            "mahak_code": row["mahak_code"],
            "name": title,
            "sku": sku,
            "woo_product_id": int(woo_pid),
            "woo_variation_id": int(woo_vid) if woo_vid else None,
            "woo_status": row.get("woo_status") or "publish",
            "old_price": row.get("last_synced_price"),
            "target_price": target_price,
            "old_stock": row.get("last_synced_stock"),
            "target_stock": target_stock,
            "payload": update_payload,
        }
        if woo_vid:
            to_update_variations.append(entry)
        else:
            to_update_products.append(entry)

    return {
        "enabled_count": len(enabled_rows),
        "to_create": to_create,
        "to_update_products": to_update_products,
        "to_update_variations": to_update_variations,
        "skipped_unchanged": skipped_unchanged,
        "skipped_no_create": skipped_no_create,
    }


def _chunks(lst: List[Any], size: int) -> List[List[Any]]:
    return [lst[i : i + size] for i in range(0, len(lst), size)]


def execute_sync(
    cfg: Dict[str, Any],
    codes: Optional[List[str]] = None,
    force: bool = False,
    dry_run: bool = False,
    client: Optional[WooClient] = None,
) -> Dict[str, Any]:
    plan = build_sync_plan(cfg, codes=codes, force=force)
    if dry_run:
        return {
            "dry_run": True,
            "enabled_count": plan["enabled_count"],
            "create_count": len(plan["to_create"]),
            "update_count": len(plan["to_update_products"]) + len(plan["to_update_variations"]),
            "skipped_unchanged": plan["skipped_unchanged"],
            "skipped_no_create": plan["skipped_no_create"],
            "preview_create": [
                {
                    "mahak_code": x["mahak_code"],
                    "name": x["name"],
                    "sku": x["sku"],
                    "price": x["target_price"],
                    "stock": x["target_stock"],
                    "status": x["status"],
                }
                for x in plan["to_create"][:100]
            ],
            "preview_update": [
                {
                    "mahak_code": x["mahak_code"],
                    "name": x["name"],
                    "sku": x["sku"],
                    "woo_product_id": x["woo_product_id"],
                    "woo_variation_id": x["woo_variation_id"],
                    "old_price": x["old_price"],
                    "new_price": x["target_price"],
                    "old_stock": x["old_stock"],
                    "new_stock": x["target_stock"],
                }
                for x in (plan["to_update_products"] + plan["to_update_variations"])[:100]
            ],
        }

    woo = client or WooClient(cfg["woo"])
    created_ok = 0
    updated_ok = 0
    errors: List[str] = []

    # 1. Batch create new selected products (25 per batch for Iranian hosts)
    for batch in _chunks(plan["to_create"], 25):
        try:
            res = woo.batch_products([b["payload"] for b in batch], [])
            created_items = res.get("create") or []
            for entry, resp_item in zip(batch, created_items):
                if isinstance(resp_item, dict) and resp_item.get("error"):
                    err_msg = str(resp_item["error"].get("message") or resp_item["error"])
                    storage.mark_sync_error(entry["mahak_code"], err_msg)
                    errors.append(f"{entry['mahak_code']}: {err_msg}")
                elif isinstance(resp_item, dict) and resp_item.get("id"):
                    storage.mark_synced(
                        mahak_code=entry["mahak_code"],
                        woo_product_id=int(resp_item["id"]),
                        woo_variation_id=None,
                        woo_sku=str(resp_item.get("sku") or entry["sku"]),
                        woo_status=str(resp_item.get("status") or entry["status"]),
                        synced_price=entry["target_price"],
                        synced_stock=entry["target_stock"],
                    )
                    created_ok += 1
        except WooError as exc:
            for entry in batch:
                storage.mark_sync_error(entry["mahak_code"], str(exc))
            errors.append(str(exc))

    # 2. Batch update linked simple products (40 per batch)
    for batch in _chunks(plan["to_update_products"], 40):
        try:
            res = woo.batch_products([], [b["payload"] for b in batch])
            updated_items = res.get("update") or []
            for entry, resp_item in zip(batch, updated_items):
                if isinstance(resp_item, dict) and resp_item.get("error"):
                    err_msg = str(resp_item["error"].get("message") or resp_item["error"])
                    storage.mark_sync_error(entry["mahak_code"], err_msg)
                    errors.append(f"{entry['mahak_code']}: {err_msg}")
                elif isinstance(resp_item, dict) and resp_item.get("id"):
                    storage.mark_synced(
                        mahak_code=entry["mahak_code"],
                        woo_product_id=int(resp_item["id"]),
                        woo_variation_id=None,
                        woo_sku=str(resp_item.get("sku") or entry["sku"]),
                        woo_status=str(resp_item.get("status") or entry["woo_status"]),
                        synced_price=entry["target_price"],
                        synced_stock=entry["target_stock"],
                    )
                    updated_ok += 1
        except WooError as exc:
            for entry in batch:
                storage.mark_sync_error(entry["mahak_code"], str(exc))
            errors.append(str(exc))

    # 3. Batch update linked variations grouped by parent product ID
    by_parent: Dict[int, List[Dict[str, Any]]] = {}
    for entry in plan["to_update_variations"]:
        by_parent.setdefault(entry["woo_product_id"], []).append(entry)

    for parent_id, vlist in by_parent.items():
        for batch in _chunks(vlist, 40):
            try:
                res = woo.batch_variations(parent_id, [b["payload"] for b in batch])
                updated_items = res.get("update") or []
                for entry, resp_item in zip(batch, updated_items):
                    if isinstance(resp_item, dict) and resp_item.get("error"):
                        err_msg = str(resp_item["error"].get("message") or resp_item["error"])
                        storage.mark_sync_error(entry["mahak_code"], err_msg)
                        errors.append(f"{entry['mahak_code']}: {err_msg}")
                    elif isinstance(resp_item, dict) and resp_item.get("id"):
                        storage.mark_synced(
                            mahak_code=entry["mahak_code"],
                            woo_product_id=parent_id,
                            woo_variation_id=int(resp_item["id"]),
                            woo_sku=str(resp_item.get("sku") or entry["sku"]),
                            woo_status=entry["woo_status"],
                            synced_price=entry["target_price"],
                            synced_stock=entry["target_stock"],
                        )
                        updated_ok += 1
            except WooError as exc:
                for entry in batch:
                    storage.mark_sync_error(entry["mahak_code"], str(exc))
                errors.append(str(exc))

    summary = (
        f"انتشار جدید: {created_ok} | بروزرسانی: {updated_ok} | "
        f"بدون تغییر: {plan['skipped_unchanged']} | خطا: {len(errors)}"
    )
    storage.add_log(
        action="woo_sync",
        message=summary,
        level="error" if errors else "success",
        details="\n".join(errors[:25]),
    )
    return {
        "dry_run": False,
        "created": created_ok,
        "updated": updated_ok,
        "skipped_unchanged": plan["skipped_unchanged"],
        "skipped_no_create": plan["skipped_no_create"],
        "errors": errors,
        "summary": summary,
    }

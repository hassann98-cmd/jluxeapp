"""Local SQLite + JSON storage for Mahak <-> WooCommerce Connector v2."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


def get_app_dir() -> str:
    """Return persistent directory next to EXE (when frozen) or script."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


DATA_DIR = os.path.join(get_app_dir(), "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
DB_PATH = os.path.join(DATA_DIR, "connector.db")
SCAN_RESULT_PATH = os.path.join(DATA_DIR, "mahak-scan.tmp.json")

DEFAULT_CONFIG: Dict[str, Any] = {
    "woo": {
        "site_url": "",
        "consumer_key": "",
        "consumer_secret": "",
        "timeout": 30,
        "verify_ssl": True,
    },
    "mahak": {
        "driver": "",
        "server": r"localhost\MAHAK",
        "database": "",
        "auth_type": "auto",        # "auto" | "windows" | "sql"
        "username": "",
        "password": "",
        "price_level": "default",   # "default" (per-good Default_CostLevel_Sell_Number) or "1".."10"
        "price_column": "",         # optional override for non-GoodInf schemas
        "store_code": "",           # optional Anbar/StoreCode filter
        "custom_sql": "",
        "detected_currency": "",    # "toman" | "rial" | ""
        "detected_schema": "",
    },
    "sync": {
        "divide_by_10": True,           # Mahak Rial -> WooCommerce Toman
        "round_to": 0,                  # 0 = no rounding, 1000 = round to 1,000 Toman
        "price_percent": 0.0,           # optional +/- percentage adjustment
        "default_new_status": "draft",  # "draft" | "publish"
        "sync_price": True,
        "sync_stock": True,
        "sync_name_on_update": False,   # preserve SEO title on existing WooCommerce products
        "create_new_products": True,    # create Woo product if enabled and not yet linked
        "auto_sync_enabled": False,
        "auto_sync_minutes": 10,
        "min_stock_for_instock": 1,
    },
}


def ensure_data_dir() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config() -> Dict[str, Any]:
    ensure_data_dir()
    if not os.path.exists(CONFIG_PATH):
        return _deep_merge(DEFAULT_CONFIG, {})
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raw = {}
        return _deep_merge(DEFAULT_CONFIG, raw)
    except Exception:
        return _deep_merge(DEFAULT_CONFIG, {})


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    ensure_data_dir()
    current = load_config()
    merged = _deep_merge(current, cfg)
    if merged["woo"].get("consumer_secret") == "********":
        merged["woo"]["consumer_secret"] = current["woo"].get("consumer_secret", "")
    if merged["mahak"].get("password") == "********":
        merged["mahak"]["password"] = current["mahak"].get("password", "")
    merged["woo"]["site_url"] = (merged["woo"].get("site_url") or "").strip().rstrip("/")
    merged["woo"]["consumer_key"] = (merged["woo"].get("consumer_key") or "").strip()
    merged["woo"]["consumer_secret"] = (merged["woo"].get("consumer_secret") or "").strip()
    merged["mahak"]["server"] = (merged["mahak"].get("server") or "").strip()
    merged["mahak"]["database"] = (merged["mahak"].get("database") or "").strip()
    if merged["mahak"].get("auth_type") not in ("auto", "windows", "sql"):
        merged["mahak"]["auth_type"] = "auto"
    pl = str(merged["mahak"].get("price_level") or "default").strip()
    if pl != "default" and pl not in {str(i) for i in range(1, 11)}:
        pl = "default"
    merged["mahak"]["price_level"] = pl

    merged["sync"]["auto_sync_minutes"] = max(1, min(1440, int(merged["sync"].get("auto_sync_minutes") or 10)))
    merged["sync"]["round_to"] = max(0, int(merged["sync"].get("round_to") or 0))
    merged["sync"]["min_stock_for_instock"] = max(0, int(merged["sync"].get("min_stock_for_instock") or 1))
    try:
        merged["sync"]["price_percent"] = float(merged["sync"].get("price_percent") or 0.0)
    except (TypeError, ValueError):
        merged["sync"]["price_percent"] = 0.0
    if merged["sync"].get("default_new_status") not in ("draft", "publish"):
        merged["sync"]["default_new_status"] = "draft"

    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)
    return merged


def masked_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    safe = json.loads(json.dumps(cfg))
    if safe["woo"].get("consumer_secret"):
        safe["woo"]["consumer_secret"] = "********"
    if safe["mahak"].get("password"):
        safe["mahak"]["password"] = "********"
    return safe


def get_conn() -> sqlite3.Connection:
    ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                mahak_code TEXT PRIMARY KEY,
                barcode TEXT DEFAULT '',
                name TEXT NOT NULL DEFAULT '',
                category TEXT DEFAULT '',
                mahak_price REAL NOT NULL DEFAULT 0,
                mahak_stock REAL NOT NULL DEFAULT 0,
                publish_enabled INTEGER NOT NULL DEFAULT 0,
                woo_product_id INTEGER DEFAULT NULL,
                woo_variation_id INTEGER DEFAULT NULL,
                woo_sku TEXT DEFAULT '',
                woo_status TEXT DEFAULT '',
                custom_title TEXT DEFAULT '',
                last_synced_price REAL DEFAULT NULL,
                last_synced_stock INTEGER DEFAULT NULL,
                last_synced_at TEXT DEFAULT '',
                last_error TEXT DEFAULT '',
                updated_from_mahak_at TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_products_publish ON products(publish_enabled);
            CREATE INDEX IF NOT EXISTS idx_products_barcode ON products(barcode);
            CREATE INDEX IF NOT EXISTS idx_products_woo_id ON products(woo_product_id);

            CREATE TABLE IF NOT EXISTS sync_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT 'info',
                action TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                details TEXT DEFAULT ''
            );
            """
        )


def add_log(action: str, message: str, level: str = "info", details: str = "") -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO sync_logs (created_at, level, action, message, details) VALUES (?, ?, ?, ?, ?)",
            (now, level, action, message, (details or "")[:4000]),
        )
        conn.execute(
            "DELETE FROM sync_logs WHERE id NOT IN (SELECT id FROM sync_logs ORDER BY id DESC LIMIT 300)"
        )


def list_logs(limit: int = 80) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM sync_logs ORDER BY id DESC LIMIT ?", (max(1, min(300, limit)),)
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_mahak_products(items: List[Dict[str, Any]]) -> Tuple[int, int]:
    """Upsert products from Mahak while preserving user's publish_enabled & Woo links."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0
    updated = 0
    with get_conn() as conn:
        existing_codes = {
            r[0] for r in conn.execute("SELECT mahak_code FROM products").fetchall()
        }
        for item in items:
            code = str(item.get("mahak_code") or "").strip()
            if not code:
                continue
            barcode = str(item.get("barcode") or "").strip()
            name = str(item.get("name") or "").strip()
            category = str(item.get("category") or "").strip()
            price = float(item.get("price") or 0)
            stock = float(item.get("stock") or 0)
            if code in existing_codes:
                conn.execute(
                    """
                    UPDATE products
                    SET barcode = ?, name = ?, category = ?, mahak_price = ?, mahak_stock = ?, updated_from_mahak_at = ?
                    WHERE mahak_code = ?
                    """,
                    (barcode, name, category, price, stock, now, code),
                )
                updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO products
                        (mahak_code, barcode, name, category, mahak_price, mahak_stock, publish_enabled, updated_from_mahak_at)
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (code, barcode, name, category, price, stock, now),
                )
                existing_codes.add(code)
                inserted += 1
    return inserted, updated


def query_products(
    search: str = "",
    tab: str = "all",
    page: int = 1,
    per_page: int = 50,
) -> Dict[str, Any]:
    where = []
    params: List[Any] = []
    s = (search or "").strip()
    if s:
        like = f"%{s}%"
        where.append("(mahak_code LIKE ? OR barcode LIKE ? OR name LIKE ? OR custom_title LIKE ? OR woo_sku LIKE ? OR category LIKE ?)")
        params.extend([like, like, like, like, like, like])

    if tab == "enabled":
        where.append("publish_enabled = 1")
    elif tab == "disabled":
        where.append("publish_enabled = 0")
    elif tab == "linked":
        where.append("woo_product_id IS NOT NULL")
    elif tab == "instock":
        where.append("mahak_stock > 0")
    elif tab == "outofstock":
        where.append("mahak_stock <= 0")
    elif tab == "errors":
        where.append("last_error != ''")

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    per_page = max(10, min(200, int(per_page or 50)))
    page = max(1, int(page or 1))
    offset = (page - 1) * per_page

    with get_conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM products{where_sql}", params).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT * FROM products{where_sql}
            ORDER BY publish_enabled DESC, (woo_product_id IS NOT NULL) DESC, mahak_stock DESC, mahak_code ASC
            LIMIT ? OFFSET ?
            """,
            params + [per_page, offset],
        ).fetchall()
        stats_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN publish_enabled = 1 THEN 1 ELSE 0 END) AS enabled,
                SUM(CASE WHEN publish_enabled = 0 THEN 1 ELSE 0 END) AS disabled,
                SUM(CASE WHEN woo_product_id IS NOT NULL THEN 1 ELSE 0 END) AS linked,
                SUM(CASE WHEN mahak_stock > 0 THEN 1 ELSE 0 END) AS instock,
                SUM(CASE WHEN last_error != '' THEN 1 ELSE 0 END) AS errors
            FROM products
            """
        ).fetchone()

    return {
        "items": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": max(1, (total + per_page - 1) // per_page),
        "stats": {k: int(stats_row[k] or 0) for k in stats_row.keys()},
    }


def set_publish_flags(codes: List[str], enabled: bool) -> int:
    clean = [str(c).strip() for c in codes if str(c).strip()]
    if not clean:
        return 0
    val = 1 if enabled else 0
    with get_conn() as conn:
        placeholders = ",".join("?" for _ in clean)
        cur = conn.execute(
            f"UPDATE products SET publish_enabled = ? WHERE mahak_code IN ({placeholders})",
            [val] + clean,
        )
        return cur.rowcount


def update_product_meta(
    mahak_code: str,
    custom_title: Optional[str] = None,
    woo_product_id: Optional[int] = None,
    woo_variation_id: Optional[int] = None,
    woo_sku: Optional[str] = None,
    clear_link: bool = False,
) -> bool:
    code = str(mahak_code or "").strip()
    if not code:
        return False
    with get_conn() as conn:
        if clear_link:
            cur = conn.execute(
                """
                UPDATE products
                SET woo_product_id = NULL, woo_variation_id = NULL, woo_sku = '', woo_status = '',
                    last_synced_price = NULL, last_synced_stock = NULL, last_error = ''
                WHERE mahak_code = ?
                """,
                (code,),
            )
            return cur.rowcount > 0
        fields = []
        vals: List[Any] = []
        if custom_title is not None:
            fields.append("custom_title = ?")
            vals.append(custom_title.strip())
        if woo_product_id is not None:
            fields.append("woo_product_id = ?")
            vals.append(int(woo_product_id) if woo_product_id > 0 else None)
        if woo_variation_id is not None:
            fields.append("woo_variation_id = ?")
            vals.append(int(woo_variation_id) if woo_variation_id > 0 else None)
        if woo_sku is not None:
            fields.append("woo_sku = ?")
            vals.append(woo_sku.strip())
        if not fields:
            return False
        vals.append(code)
        cur = conn.execute(f"UPDATE products SET {', '.join(fields)} WHERE mahak_code = ?", vals)
        return cur.rowcount > 0


def get_enabled_products(codes: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        if codes:
            clean = [str(c).strip() for c in codes if str(c).strip()]
            if not clean:
                return []
            ph = ",".join("?" for _ in clean)
            rows = conn.execute(
                f"SELECT * FROM products WHERE publish_enabled = 1 AND mahak_code IN ({ph})",
                clean,
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM products WHERE publish_enabled = 1").fetchall()
    return [dict(r) for r in rows]


def mark_synced(
    mahak_code: str,
    woo_product_id: int,
    woo_variation_id: Optional[int],
    woo_sku: str,
    woo_status: str,
    synced_price: float,
    synced_stock: int,
) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE products
            SET woo_product_id = ?, woo_variation_id = ?, woo_sku = ?, woo_status = ?,
                last_synced_price = ?, last_synced_stock = ?, last_synced_at = ?, last_error = ''
            WHERE mahak_code = ?
            """,
            (woo_product_id, woo_variation_id, woo_sku, woo_status, synced_price, synced_stock, now, mahak_code),
        )


def mark_sync_error(mahak_code: str, err: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE products SET last_error = ? WHERE mahak_code = ?",
            ((err or "")[:500], mahak_code),
        )


def link_woo_matches(sku_map: Dict[str, Dict[str, Any]], auto_enable: bool = False) -> int:
    """Link local Mahak products to existing WooCommerce items by matching SKU against mahak_code or barcode."""
    matched = 0
    with get_conn() as conn:
        rows = conn.execute("SELECT mahak_code, barcode, woo_sku FROM products").fetchall()
        for r in rows:
            candidates = [
                str(r["woo_sku"] or "").strip(),
                str(r["mahak_code"] or "").strip(),
                str(r["barcode"] or "").strip(),
            ]
            hit = None
            hit_sku = ""
            for cand in candidates:
                if cand and cand in sku_map:
                    hit = sku_map[cand]
                    hit_sku = cand
                    break
            if not hit:
                continue
            if auto_enable:
                conn.execute(
                    """
                    UPDATE products
                    SET woo_product_id = ?, woo_variation_id = ?, woo_sku = ?, woo_status = ?, publish_enabled = 1, last_error = ''
                    WHERE mahak_code = ?
                    """,
                    (hit["product_id"], hit.get("variation_id"), hit_sku, hit.get("status", "publish"), r["mahak_code"]),
                )
            else:
                conn.execute(
                    """
                    UPDATE products
                    SET woo_product_id = ?, woo_variation_id = ?, woo_sku = ?, woo_status = ?, last_error = ''
                    WHERE mahak_code = ?
                    """,
                    (hit["product_id"], hit.get("variation_id"), hit_sku, hit.get("status", "publish"), r["mahak_code"]),
                )
            matched += 1
    return matched

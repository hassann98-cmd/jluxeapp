"""Mahak <-> WooCommerce Selective Connector v2 (Local Flask Web App + Auto-Auth + Auto-Sync)."""
from __future__ import annotations

import os
import sys

# IMPORTANT: Handle elevated UAC scan helper BEFORE importing/starting Flask or opening browser!
if len(sys.argv) >= 2 and sys.argv[1] == "--mahak-scan":
    import mahak_cred
    import storage

    target_file = sys.argv[2] if len(sys.argv) >= 3 else storage.SCAN_RESULT_PATH
    mahak_cred.run_scan_child(target_file)
    sys.exit(0)

import threading
import time
import webbrowser
from typing import Any, Dict

from flask import Flask, jsonify, render_template, request

import mahak_cred
import mahak_db
import storage
import sync_engine
from woo_client import WooClient, WooError


def _resource_path(rel: str) -> str:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, rel)  # type: ignore[attr-defined]
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), rel)


app = Flask(__name__, template_folder=_resource_path("templates"))
app.config["JSON_AS_ASCII"] = False

_sync_lock = threading.Lock()
_scheduler_state: Dict[str, Any] = {
    "running": False,
    "last_run": "",
    "last_result": "",
}


def _auto_sync_loop() -> None:
    while True:
        cfg = storage.load_config()
        sync_cfg = cfg.get("sync", {})
        minutes = max(1, int(sync_cfg.get("auto_sync_minutes") or 10))
        if sync_cfg.get("auto_sync_enabled"):
            if _sync_lock.acquire(blocking=False):
                _scheduler_state["running"] = True
                try:
                    if cfg["mahak"].get("database"):
                        items, _ = mahak_db.fetch_mahak_products(cfg["mahak"])
                        storage.upsert_mahak_products(items)
                    if cfg["woo"].get("site_url") and cfg["woo"].get("consumer_key"):
                        res = sync_engine.execute_sync(cfg, force=False, dry_run=False)
                        _scheduler_state["last_result"] = res.get("summary", "")
                except Exception as exc:
                    _scheduler_state["last_result"] = f"خطا: {exc}"
                    storage.add_log("auto_sync", f"خطا در همگام‌سازی خودکار: {exc}", level="error")
                finally:
                    _scheduler_state["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    _scheduler_state["running"] = False
                    _sync_lock.release()
        for _ in range(minutes * 6):
            time.sleep(10)
            new_cfg = storage.load_config()
            if not new_cfg.get("sync", {}).get("auto_sync_enabled"):
                break


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status", methods=["GET"])
def api_status():
    cfg = storage.load_config()
    mahak_running = len(mahak_cred.find_mahak_pids()) > 0
    return jsonify(
        {
            "ok": True,
            "config": storage.masked_config(cfg),
            "drivers": mahak_db.list_odbc_drivers(),
            "instances": mahak_db.discover_sql_instances(),
            "mahak_running": mahak_running,
            "scheduler": _scheduler_state,
            "data_dir": storage.DATA_DIR,
        }
    )


@app.route("/api/config", methods=["POST"])
def api_save_config():
    body = request.get_json(silent=True) or {}
    custom_sql = ((body.get("mahak") or {}).get("custom_sql") or "").strip()
    if custom_sql:
        ok, err = mahak_db.is_readonly_select(custom_sql)
        if not ok:
            return jsonify({"ok": False, "error": err}), 400
    saved = storage.save_config(body)
    storage.add_log("config", "تنظیمات اتصال ذخیره شد.", level="info")
    return jsonify({"ok": True, "config": storage.masked_config(saved)})


@app.route("/api/mahak/autodetect", methods=["POST"])
def api_mahak_autodetect():
    body = request.get_json(silent=True) or {}
    cfg = storage.load_config()
    mahak_cfg = dict(cfg["mahak"])
    mahak_cfg.update(body.get("mahak") or {})
    if mahak_cfg.get("password") == "********":
        mahak_cfg["password"] = cfg["mahak"].get("password", "")
    try:
        res = mahak_db.auto_detect_from_running_mahak(mahak_cfg)
        fresh = storage.load_config()
        return jsonify(
            {
                "ok": True,
                **res,
                "config": storage.masked_config(fresh),
            }
        )
    except Exception as exc:
        storage.add_log("mahak_autodetect", f"خطا در تشخیص خودکار محک: {exc}", level="error")
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/mahak/databases", methods=["POST"])
def api_mahak_databases():
    body = request.get_json(silent=True) or {}
    cfg = storage.load_config()
    mahak_cfg = dict(cfg["mahak"])
    mahak_cfg.update(body.get("mahak") or {})
    if mahak_cfg.get("password") == "********":
        mahak_cfg["password"] = cfg["mahak"].get("password", "")
    try:
        dbs = mahak_db.list_databases(mahak_cfg)
        return jsonify({"ok": True, "databases": dbs, "config": storage.masked_config(storage.load_config())})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/mahak/test", methods=["POST"])
def api_mahak_test():
    body = request.get_json(silent=True) or {}
    cfg = storage.load_config()
    mahak_cfg = dict(cfg["mahak"])
    mahak_cfg.update(body.get("mahak") or {})
    if mahak_cfg.get("password") == "********":
        mahak_cfg["password"] = cfg["mahak"].get("password", "")
    try:
        with mahak_db.connect_readonly(mahak_cfg) as conn:
            meta = mahak_db.detect_mahak_schema(
                conn,
                price_level=mahak_cfg.get("price_level") or "default",
                price_column=mahak_cfg.get("price_column") or "",
                store_code=mahak_cfg.get("store_code") or "",
            )
            currency = mahak_db.read_mahak_currency(conn)
            levels = mahak_db.read_sale_level_names(conn)
        return jsonify(
            {
                "ok": True,
                "meta": meta,
                "currency": currency,
                "price_levels": levels,
                "config": storage.masked_config(storage.load_config()),
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/mahak/import", methods=["POST"])
def api_mahak_import():
    cfg = storage.load_config()
    try:
        items, meta = mahak_db.fetch_mahak_products(cfg["mahak"])
        inserted, updated = storage.upsert_mahak_products(items)
        unit_txt = "تومان" if meta.get("currency") == "toman" else ("ریال" if meta.get("currency") == "rial" else "")
        unit_note = f" | واحد پول محک: {unit_txt}" if unit_txt else ""
        msg = f"دریافت از محک انجام شد: {len(items)} کالا ({inserted} جدید، {updated} بروزرسانی). ساختار: {meta.get('schema_name', '')}{unit_note}"
        storage.add_log("mahak_import", msg, level="success")
        return jsonify(
            {
                "ok": True,
                "count": len(items),
                "inserted": inserted,
                "updated": updated,
                "schema_name": meta.get("schema_name", ""),
                "currency": meta.get("currency", ""),
                "message": msg,
            }
        )
    except Exception as exc:
        storage.add_log("mahak_import", f"خطا در خواندن از محک: {exc}", level="error")
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/woo/test", methods=["POST"])
def api_woo_test():
    body = request.get_json(silent=True) or {}
    cfg = storage.load_config()
    woo_cfg = dict(cfg["woo"])
    woo_cfg.update(body.get("woo") or {})
    if woo_cfg.get("consumer_secret") == "********":
        woo_cfg["consumer_secret"] = cfg["woo"].get("consumer_secret", "")
    try:
        res = WooClient(woo_cfg).test_connection()
        return jsonify({"ok": True, "total_products": res["total_products"]})
    except WooError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/woo/match", methods=["POST"])
def api_woo_match():
    body = request.get_json(silent=True) or {}
    auto_enable = bool(body.get("auto_enable", False))
    cfg = storage.load_config()
    try:
        sku_map = WooClient(cfg["woo"]).fetch_all_sku_map()
        matched = storage.link_woo_matches(sku_map, auto_enable=auto_enable)
        msg = f"تطبیق با ووکامرس انجام شد: {len(sku_map)} شناسه در سایت بررسی شد و {matched} کالا به محک متصل شد."
        storage.add_log("woo_match", msg, level="success")
        return jsonify({"ok": True, "woo_skus": len(sku_map), "matched": matched, "message": msg})
    except WooError as exc:
        storage.add_log("woo_match", f"خطای تطبیق ووکامرس: {exc}", level="error")
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/products", methods=["GET"])
def api_products():
    search = request.args.get("search", "")
    tab = request.args.get("tab", "all")
    page = int(request.args.get("page", 1) or 1)
    per_page = int(request.args.get("per_page", 50) or 50)
    cfg = storage.load_config()
    data = storage.query_products(search=search, tab=tab, page=page, per_page=per_page)
    sync_cfg = cfg["sync"]
    for item in data["items"]:
        item["computed_woo_price"] = sync_engine.compute_woo_price(item["mahak_price"], sync_cfg)
        item["computed_woo_stock"] = sync_engine.compute_woo_stock(item["mahak_stock"])
    return jsonify({"ok": True, **data})


@app.route("/api/products/toggle", methods=["POST"])
def api_products_toggle():
    body = request.get_json(silent=True) or {}
    codes = body.get("codes") or []
    enabled = bool(body.get("enabled", False))
    changed = storage.set_publish_flags(codes, enabled)
    return jsonify({"ok": True, "changed": changed})


@app.route("/api/products/edit", methods=["POST"])
def api_products_edit():
    body = request.get_json(silent=True) or {}
    code = str(body.get("mahak_code") or "").strip()
    if not code:
        return jsonify({"ok": False, "error": "کد کالا مشخص نیست."}), 400
    ok = storage.update_product_meta(
        mahak_code=code,
        custom_title=body.get("custom_title"),
        woo_product_id=body.get("woo_product_id"),
        woo_variation_id=body.get("woo_variation_id"),
        woo_sku=body.get("woo_sku"),
        clear_link=bool(body.get("clear_link", False)),
    )
    return jsonify({"ok": ok})


@app.route("/api/sync/preview", methods=["POST"])
def api_sync_preview():
    body = request.get_json(silent=True) or {}
    codes = body.get("codes")
    force = bool(body.get("force", False))
    cfg = storage.load_config()
    res = sync_engine.execute_sync(cfg, codes=codes, force=force, dry_run=True)
    return jsonify({"ok": True, **res})


@app.route("/api/sync/run", methods=["POST"])
def api_sync_run():
    body = request.get_json(silent=True) or {}
    codes = body.get("codes")
    force = bool(body.get("force", False))
    cfg = storage.load_config()
    if not _sync_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "یک همگام‌سازی هم‌اکنون در حال اجرا است. چند ثانیه صبر کنید."}), 409
    try:
        res = sync_engine.execute_sync(cfg, codes=codes, force=force, dry_run=False)
        return jsonify({"ok": True, **res})
    except Exception as exc:
        storage.add_log("woo_sync", f"خطا: {exc}", level="error")
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        _sync_lock.release()


@app.route("/api/logs", methods=["GET"])
def api_logs():
    return jsonify({"ok": True, "logs": storage.list_logs(100)})


def main() -> None:
    storage.init_db()
    t = threading.Thread(target=_auto_sync_loop, daemon=True)
    t.start()
    host = "127.0.0.1"
    port = int(os.environ.get("PORT", "5075"))
    url = f"http://{host}:{port}"
    print("====================================================")
    print("  Mahak -> WooCommerce Connector v2")
    print(f"  Open in browser: {url}")
    print("  Keep this window open while syncing.")
    print("====================================================")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host=host, port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()

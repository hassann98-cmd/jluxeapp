"""
پنل مدیریت فروشگاه جهیزیه لوکس - نسخه نهایی کامل
parse_csv با تشخیص هوشمند ستون از روی هدر
"""
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException
from woocommerce import API
import urllib3, json, os, csv, io, time, sys, traceback, threading
import requests
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# دو حالت جداگانه هست که print() متن فارسی می‌تواند کل برنامه را کرش کند:
# ۱) کنسول متصل است ولی کدپیجش UTF-8 نیست (مثلاً cp1256 روی برخی سیستم‌های ویندوزی)
#    → UnicodeEncodeError.
# ۲) build ویندوزی/بی‌کنسول (app.spec با console=False) اصلاً کنسولی ندارد، پس
#    sys.stdout/sys.stderr برابر None هستند → هر print() با AttributeError کرش می‌کند.
# این‌جا هر دو حالت را می‌پوشانیم: اگر None بود یک writer خالی جایگزینش می‌کنیم،
# وگرنه encoding را به UTF-8 وصل می‌کنیم.
class _NullWriter:
    def write(self, *a, **k): pass
    def flush(self, *a, **k): pass

if sys.stdout is None:
    sys.stdout = _NullWriter()
if sys.stderr is None:
    sys.stderr = _NullWriter()
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # سقف ۳۲ مگابایت برای آپلود CSV/عکس

_STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

@app.before_request
def _same_origin_guard():
    """پنل روی loopback اجرا می‌شود؛ بدون این محافظ، هر سایت دیگری می‌توانست با یک
    درخواست cross-site (مثلاً فرم multipart به 127.0.0.1:5000/api/upload-csv) فایل CSV
    را عوض کند و موجودی فروشگاه واقعی را خراب کند.
    - Host باید در لیست مجاز باشد (ضد DNS-Rebinding).
    - اگر هدر Origin آمده باشد، باید با همان میزبان هم‌خوان باشد (ضد CSRF).
    درخواست‌های بدون Origin (curl، اسکریپت‌های محلی) مجاز می‌مانند."""
    host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower()
    if host not in ALLOWED_HOSTS:
        return jsonify({"status": "error", "message": "میزبان درخواست مجاز نیست"}), 403
    if request.method in _STATE_CHANGING_METHODS:
        origin = request.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.netloc != request.host:
                return jsonify({"status": "error", "message": "مبدأ درخواست مجاز نیست"}), 403
    return None

@app.errorhandler(HTTPException)
def _http_error(e):
    """به‌جای صفحهٔ HTML خام (که فرانت‌اند با JSON.parse روی آن خطا می‌دهد)، همیشه JSON برگردان."""
    return jsonify({"status": "error", "message": e.description or e.name}), e.code or 500

@app.errorhandler(Exception)
def _unhandled_error(e):
    traceback.print_exc()
    return jsonify({"status": "error", "message": f"{type(e).__name__}: {e}"}), 500

MAPPING_FILE  = os.path.join(APP_DIR, "mapping.json")
PRODUCTS_CSV  = os.path.join(APP_DIR, "file1.csv")
PREV_SNAPSHOT = os.path.join(APP_DIR, "prev_snapshot.json")
DRAFTS_FILE   = os.path.join(APP_DIR, "local_drafts.json")
MAHAK_REG     = os.path.join(APP_DIR, "mahak_registrations.json")
BRANDS_FILE   = os.path.join(APP_DIR, "brands.json")
CUSTOM_CATS   = os.path.join(APP_DIR, "custom_cats.json")
CSV_COLS_FILE = os.path.join(APP_DIR, "csv_columns.json")
CSV_STATE_FILE = os.path.join(APP_DIR, "csv_state.json")
CSV_DIFF_FILE  = os.path.join(APP_DIR, "csv_diff.json")
SYNC_LOG_FILE  = os.path.join(APP_DIR, "mapping_sync_log.json")
UPLOAD_SYNC_STATUS_FILE = os.path.join(APP_DIR, "upload_sync_status.json")
CACHE = {}
_upload_sync_lock = threading.Lock()

CONFIG_FILE = os.path.join(APP_DIR, "config.json")

def _load_config_file():
    """config.json کنار app.py/exe را می‌خواند. خطای فایل، اجرای برنامه را متوقف نمی‌کند."""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"⚠️ config.json خوانده نشد: {e}")
        return {}

_CONFIG = _load_config_file()

def cfg(*keys, default=""):
    """اول محیط (env)، بعد config.json، بعد مقدار پیش‌فرض.
    نام env با پیشوند JLUXE_ و حروف بزرگ است، مثلاً wc_key → JLUXE_WC_KEY."""
    for key in keys:
        env_name = "JLUXE_" + key.upper()
        val = os.environ.get(env_name)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
        val = _CONFIG.get(key)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return default

# ⚠️ امنیت: این کلیدها قبلاً داخل سورس عمومی بوده‌اند و باید در ووکامرس/وردپرس «بازتولید» شوند.
# مقداردهی به ترتیب: config.json → متغیر محیطی → مقدار قدیمی (فقط برای سازگاری موقت).
WC_URL    = cfg("wc_url", default="https://jluxe.ir").rstrip("/")
WC_KEY    = cfg("wc_key", default="ck_381bdddab9250e5e48dc9885aa0a8958321bd705")
WC_SECRET = cfg("wc_secret", default="cs_d70485eb201ebd092c5102b12b51c9cd00d26f90")

# نکته مهم: Consumer Key/Secret بالا فقط برای API خودِ ووکامرس (wp-json/wc/v3) معتبرند.
# برای آپلود عکس باید به بخش هسته‌ای وردپرس (wp-json/wp/v2/media) وصل بشیم که این کلیدها
# رو اصلاً به‌عنوان احراز هویت نمی‌شناسه (باعث خطای "اجازهٔ ایجاد نوشته ندارید" می‌شه).
# راه‌حل: یک "Application Password" واقعی وردپرس بسازید:
#   1) وارد پیشخوان وردپرس بشید → کاربران → پروفایل کاربری که ادمین/مدیر فروشگاهه
#   2) پایین صفحه بخش "گذرواژه‌های برنامه" (Application Passwords) رو پیدا کنید
#   3) یک اسم دلخواه (مثلاً JLuxe Admin) بزنید و دکمهٔ ساخت رو بزنید
#   4) گذرواژه‌ای که نشون داده می‌شه (فرمت: xxxx xxxx xxxx xxxx xxxx xxxx) رو کپی و در
#      config.json (کلید wp_app_password) یا متغیر محیطی JLUXE_WP_APP_PASSWORD بگذارید.
WP_USERNAME     = cfg("wp_username", default="hassann98")  # نام کاربری وردپرس (نه Consumer Key ووکامرس)
WP_APP_PASSWORD = cfg("wp_app_password", default="97pa NEi5 ivVl I6Vs h1Vc 6VvF")  # گذرواژهٔ برنامهٔ وردپرس

# میزبان‌هایی که سرور به آن‌ها پاسخ می‌دهد. برای جلوگیری از حملات DNS-Rebinding و
# دسترسی سایت‌های دیگر به پنل محلی، فقط loopback مجاز است. در صورت نیاز می‌توانید
# با config.json (کلید allowed_hosts) یا JLUXE_ALLOWED_HOSTS گسترش دهید.
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
# مقدار مجاز: یا لیست JSON در config.json (["127.0.0.1"]) یا رشتهٔ جداشده با کاما در env
_raw_hosts = _CONFIG.get("allowed_hosts")
if isinstance(_raw_hosts, (list, tuple)):
    _host_items = [str(x) for x in _raw_hosts]
elif os.environ.get("JLUXE_ALLOWED_HOSTS"):
    _host_items = os.environ["JLUXE_ALLOWED_HOSTS"].split(",")
else:
    _host_items = str(_raw_hosts or "").split(",")
for _h in _host_items:
    # در مقایسهٔ میزبان پورت حذف می‌شود، پس اینجا هم حذفش می‌کنیم
    _name = _h.strip().lower().rsplit(":", 1)[0].strip("[]")
    if _name:
        ALLOWED_HOSTS.add(_name)

SITE_BASE = cfg("site_base", default=WC_URL).rstrip("/")

# ── helpers ────────────────────────────────────────────────────────────────
def wc():
    if not WC_KEY or not WC_SECRET:
        raise RuntimeError("کلیدهای ووکامرس تنظیم نشده‌اند (config.json یا متغیرهای محیطی JLUXE_WC_KEY/JLUXE_WC_SECRET)")
    return API(url=WC_URL, consumer_key=WC_KEY, consumer_secret=WC_SECRET,
               version="wc/v3", timeout=40, verify=False)

def sync_stock_item(w, product_id, variation_id, stock):
    payload = {"manage_stock": True, "stock_quantity": int(stock),
               "stock_status": "instock" if int(stock) > 0 else "outofstock",
               "backorders": "no"}
    resp = w.put(f"products/{product_id}/variations/{variation_id}", payload) if variation_id else w.put(f"products/{product_id}", payload)
    js = resp.json()
    if getattr(resp, 'status_code', 200) >= 400 or (isinstance(js, dict) and js.get('code')):
        raise RuntimeError(js.get('message', 'خطا در سینک موجودی') if isinstance(js, dict) else str(js))
    return js

def mapping_target(mapping_value):
    if isinstance(mapping_value, dict):
        pid = mapping_value.get("product_id") or mapping_value.get("id")
        vid = mapping_value.get("variation_id") or None
        if isinstance(vid, str) and not vid.strip():
            vid = None
        return {
            "product_id": pid,
            "variation_id": vid,
            "display_name": mapping_value.get("display_name", ""),
        }
    if mapping_value:
        return {"product_id": mapping_value, "variation_id": None, "display_name": ""}
    return {"product_id": None, "variation_id": None, "display_name": ""}

def attach_mapping(product, mapping):
    target = mapping_target(mapping.get(str(product.get("code"))))
    product["mapped_id"] = target["product_id"]
    product["variation_id"] = target["variation_id"]
    product["mapped_name"] = target["display_name"]
    return product

def sync_mapped_stocks(products, progress_cb=None):
    mapping = jload(MAPPING_FILE, {})
    w = wc()
    report = {"synced": [], "failed": [], "unmapped": []}
    total = len(products)
    for i, p in enumerate(products):
        target = mapping_target(mapping.get(str(p.get("code"))))

        if not target["product_id"]:
            report["unmapped"].append({
                "code": p.get("code"),
                "name": p.get("name", ""),
                "stock": p.get("stock", 0),
                "mapped_id": None,
                "variation_id": None,
                "mapped_name": target["display_name"],
            })
            if progress_cb:
                progress_cb(i + 1, total)
            continue

        item = {
            "code": p.get("code"),
            "name": p.get("name", ""),
            "stock": p.get("stock", 0),
            "mapped_id": target["product_id"],
            "variation_id": target["variation_id"],
            "mapped_name": target["display_name"],
        }

        try:
            product_id, variation_id, resolved = resolve_sync_target(
                target["product_id"], target["variation_id"]
            )
            item["mapped_id"] = product_id
            item["variation_id"] = variation_id
            if resolved and not target["variation_id"]:
                item["mapped_name"] = target["display_name"] or resolved.get("name") or resolved.get("sku") or ""
                item["resolved_variation_id"] = resolved.get("id")

            sync_stock_item(w, product_id, variation_id, p.get("stock", 0))
            item["target_type"] = "variation" if variation_id else "product"
            if variation_id:
                item["resolved_variation_id"] = variation_id
            report["synced"].append(item)
        except Exception as e:
            item["message"] = str(e)
            report["failed"].append(item)
        if progress_cb:
            progress_cb(i + 1, total)
    # ثبت زمان آخرین سک موفق در state (سایر فیلدها حفظ می‌شوند)
    try:
        _state = jload(CSV_STATE_FILE, {})
        _state["last_synced_at"] = time.time()
        jsave(CSV_STATE_FILE, _state)
    except Exception as e:
        app.logger.warning(f"could not update last_synced_at: {e}")

    cache_clear("sync_mapped_stocks")
    return report


def _start_background_csv_sync(products_to_sync):
    """sync موجودی کالاهای متصل را در یک ترد پس‌زمینه اجرا می‌کند تا درخواست آپلود CSV
    فوراً برگردد (به‌جای مسدود ماندن چند دقیقه‌ای پشت صدها فراخوانی متوالی ووکامرس).
    وضعیت پیشرفت در UPLOAD_SYNC_STATUS_FILE نوشته می‌شود تا فرانت‌اند آن را poll کند."""
    total = len(products_to_sync)
    started_at = time.time()
    with _upload_sync_lock:
        jsave(UPLOAD_SYNC_STATUS_FILE, {"status": "running", "done": 0, "total": total, "started_at": started_at})

    def _progress(done, total_):
        with _upload_sync_lock:
            jsave(UPLOAD_SYNC_STATUS_FILE, {"status": "running", "done": done, "total": total_, "started_at": started_at})

    def _run():
        try:
            report = sync_mapped_stocks(products_to_sync, progress_cb=_progress)
            with _upload_sync_lock:
                jsave(UPLOAD_SYNC_STATUS_FILE, {"status": "done", "done": total, "total": total, "started_at": started_at, "finished_at": time.time(), "report": report})
        except Exception as e:
            print("⚠️ background csv sync failed:\n" + traceback.format_exc())
            with _upload_sync_lock:
                jsave(UPLOAD_SYNC_STATUS_FILE, {"status": "error", "message": str(e), "finished_at": time.time()})

    threading.Thread(target=_run, daemon=True).start()


def _celery_worker_online(timeout=1.0):
    """آیا کارگری واقعاً به بروکر وصل است؟
    قبلاً فقط `tasks.delay()` صدا زده می‌شد: اگر Redis بالا بود ولی هیچ worker ای
    اجرا نمی‌شد، تسک در صف می‌ماند، سینک موجودی هرگز انجام نمی‌شد و UI هم پیام
    «شروع شد» می‌داد. این تابع همان حالت را تشخیص می‌دهد."""
    try:
        from celery_app import celery
        return bool(celery.control.ping(timeout=timeout))
    except Exception as e:
        print(f"[celery] ping ناموفق: {e}")
        return False


def start_csv_sync(products_to_sync):
    """سینک را در مطمئن‌ترین مسیر موجود اجرا می‌کند.
    خروجی: (sync_mode, task_id) — sync_mode یکی از async/background."""
    pref = str(cfg("sync_mode", default="auto")).lower()
    if pref != "thread":
        try:
            from tasks import sync_mapped_stocks_task  # noqa: F401
            if _celery_worker_online():
                task = sync_mapped_stocks_task.delay(products_to_sync)
                return "async", task.id
            print("[celery] worker فعالی پیدا نشد؛ سینک در ترد پس‌زمینه اجرا می‌شود")
        except Exception as e:
            print(f"[celery] در دسترس نیست ({e})؛ سینک در ترد پس‌زمینه اجرا می‌شود")
    _start_background_csv_sync(products_to_sync)
    return "background", None


def variation_attr_signature(attrs):
    return {(str(a.get('id') or a.get('name') or '').lower(), str(a.get('option') or '').lower()) for a in (attrs or []) if a.get('option') or a.get('name')}

def variation_is_default(parent, variation):
    """تشخیص واریانت پیش‌فرض با در نظر گرفتن تفاوت «اسلاگ/نام» مقدارها.
    نسخهٔ قبلی signature خام را مقایسه می‌کرد و چون ووکامرس در default_attributes
    اسلاگ ترم را می‌دهد ولی در attributes واریانت نام نمایشی را، هیچ‌وقت match نمی‌شد."""
    return variation_matches_default_map(variation, build_default_attrs_acceptable_map(parent.get('default_attributes') or []))

def variation_matches_default_map(variation, default_map):
    attrs = variation.get('attributes', []) or []
    if not default_map or not attrs:
        return False
    matched = 0
    for a in attrs:
        key = str(a.get('id') or a.get('name') or '').lower()
        opt = str(a.get('option') or '').lower()
        if key in default_map and opt in default_map[key]:
            matched += 1
    return matched > 0 and matched == len(default_map)

def _product_snapshot(product_id):
    """نوع/واریانت‌های یک محصول را با کش کوتاه‌مدت برمی‌گرداند تا در سینک صدها کالا
    برای هر کالا دو-سه درخواست تکراری به ووکامرس نزنیم."""
    key = ('product_snapshot', product_id)
    cached = cache_get(key, ttl=300)
    if cached is not None:
        return cached
    parent = wc().get(f"products/{product_id}").json()
    parent = parent if isinstance(parent, dict) else {}
    vars_ = None
    if parent.get('type') == 'variable':
        try:
            vars_ = wc_get_all(f"products/{product_id}/variations", max_pages=10)
        except Exception as e:
            print(f"snapshot variations {product_id}: {e}")
            vars_ = []
    snap = (parent, vars_)
    return cache_set(key, snap)

def resolve_sync_target(product_id, variation_id=None):
    if not product_id:
        raise RuntimeError("شناسه محصول مقصد نامعتبر است")
    if variation_id:
        return product_id, variation_id, None
    parent, vars_ = _product_snapshot(product_id)
    if not parent:
        raise RuntimeError(f"محصول {product_id} در سایت پیدا نشد")
    if parent.get('type') == 'variable':
        default_map = build_default_attrs_acceptable_map(parent.get('default_attributes') or [])
        chosen = next((v for v in (vars_ or []) if variation_matches_default_map(v, default_map)), None)
        if chosen:
            return product_id, chosen.get('id'), chosen
        if not default_map:
            raise RuntimeError("این محصول متغیر است و واریانت پیش‌فرض هم ندارد؛ لطفاً یک واریانت مشخص به آن وصل کنید")
        raise RuntimeError("این محصول متغیر است اما variation_id مشخص نشده؛ لطفا واریانت درست را به آن وصل کنید")
    return product_id, None, None

def get_attribute_terms_cached(attr_id, _cache={}):
    """ترم‌های یک ویژگی سراسری ووکامرس را می‌گیرد (id, name, slug). در حافظه کش می‌شود
    چون معمولاً چندبار در یک درخواست لازم می‌شود."""
    if attr_id in _cache:
        return _cache[attr_id]
    try:
        terms = wc().get(f"products/attributes/{attr_id}/terms", params={"per_page": 100}).json()
        if not isinstance(terms, list):
            terms = []
    except Exception:
        terms = []
    _cache[attr_id] = terms
    return terms

def build_default_attrs_acceptable_map(default_attrs):
    """نکته کلیدی ووکامرس: در default_attributes محصول، مقدار option برای ویژگی‌های
    سراسری «اسلاگ» ترم است (مثلاً mocha-nescafe)، ولی در attributes خودِ واریانت مقدار
    option «نام نمایشی» ترم است (مثلاً موکا (نسکافه‌ای)). این تابع برای هر ویژگی، مجموعه‌ای
    از مقادیر قابل‌قبول (هم اسلاگ هم نام) می‌سازد تا مقایسه درست انجام شود."""
    result = {}
    for da in (default_attrs or []):
        key = str(da.get('id') or da.get('name') or '').lower()
        da_option = str(da.get('option') or '').lower()
        acceptable = {da_option}
        attr_id = da.get('id')
        if attr_id:
            for t in get_attribute_terms_cached(attr_id):
                slug = str(t.get('slug', '')).lower()
                name = str(t.get('name', '')).lower()
                if slug == da_option or name == da_option:
                    acceptable.add(slug)
                    acceptable.add(name)
                    break
        result[key] = acceptable
    return result

def resolve_default_attributes_for_save(default_attrs):
    """قبل از ارسال default_attributes به ووکامرس، اگر option یک ویژگی سراسری به‌صورت نام
    نمایشی داده شده باشد (نه اسلاگ)، آن را به اسلاگ واقعی ترم تبدیل می‌کند. ووکامرس برای
    ویژگی‌های سراسری انتظار اسلاگ دارد، وگرنه پیش‌فرض به‌درستی ثبت/تشخیص داده نمی‌شود."""
    resolved = []
    for da in (default_attrs or []):
        da = dict(da)
        attr_id = da.get('id')
        option_value = str(da.get('option') or '')
        if attr_id and option_value:
            ov_lower = option_value.lower()
            for t in get_attribute_terms_cached(attr_id):
                if str(t.get('slug', '')).lower() == ov_lower or str(t.get('name', '')).lower() == ov_lower:
                    da['option'] = t.get('slug', option_value)
                    break
        resolved.append(da)
    return resolved

def variation_payload(parent, v):
    category_ids = [c.get('id') for c in parent.get('categories', []) if c.get('id')]
    attrs = v.get('attributes', []) or []
    attr_str = ', '.join([f"{a.get('name','')}: {a.get('option','')}" for a in attrs if a.get('option') or a.get('name')])
    stock = v.get('stock_quantity') if v.get('manage_stock') else (1 if v.get('stock_status') == 'instock' else 0)
    default_attrs = parent.get('default_attributes', []) or []
    is_default = False
    if default_attrs and attrs:
        default_map = build_default_attrs_acceptable_map(default_attrs)
        matched = 0
        for a in attrs:
            a_key = str(a.get('id') or a.get('name') or '').lower()
            a_opt = str(a.get('option') or '').lower()
            if a_key in default_map and a_opt in default_map[a_key]:
                matched += 1
        is_default = matched > 0 and matched == len(default_map)
    parent_images = parent.get('images', []) or []
    image = (v.get('image') or {}).get('src') or (parent_images[0].get('src') if parent_images else '')
    return {
        "id": v.get('id'), "variation_id": v.get('id'), "parent_id": parent.get('id'),
        "name": f"{parent.get('name','')} / {attr_str or ('متغیر #' + str(v.get('id')))}",
        "variation_name": attr_str or f"متغیر #{v.get('id')}",
        "sku": v.get('sku') or f"VAR-{v.get('id')}", "type": "variation",
        "price": v.get('regular_price','0'), "sale_price": v.get('sale_price',''),
        "stock_quantity": stock or 0, "manage_stock": bool(v.get('manage_stock')),
        "stock_status": v.get('stock_status',''), "status": v.get('status',''),
        "category_ids": category_ids, "attributes": attrs, "is_default_variation": is_default,
        "image": image,
    }

def jload(path, default):
    """خواندن JSON. اگر فایل خراب باشد، به‌جای برگرداندن بی‌صدای مقدار پیش‌فرض
    (که باعث از دست رفتن دائمی mapping می‌شود) فایل خراب را کنار می‌گذارد تا قابل
    بازیابی باشد و خطا را چاپ می‌کند."""
    if not os.path.exists(path):
        return default
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"⚠️ فایل JSON خراب است ({os.path.basename(path)}): {e}")
        try:
            os.replace(path, f"{path}.corrupt-{int(time.time())}")
            print("   نسخهٔ خراب با پسوند .corrupt-... نگه‌داری شد.")
        except Exception:
            pass
        return default

def jsave(path, data):
    """نوشتن اتمیک: اول در فایل موقت، بعد replace. اگر برنامه وسط نوشتن بسته شود،
    فایل اصلی نیمه‌کاره/خراب نمی‌شود (مشکل قبلی که باعث از دست رفتن کل mapping می‌شد)."""
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        # در محیط‌های محدود (مثلاً فایل قفل/فقط‌خواندنی) حداقل داده از دست نرود
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

def cache_get(key, ttl=90):
    item = CACHE.get(key)
    if item and time.time() - item['ts'] < ttl:
        return item['data']
    return None

def cache_set(key, data, max_entries=800):
    # جلوگیری از رشد بی‌نهایت کش در اجرای طولانی‌مدت (هر جستجوی جدید یک کلید می‌سازد)
    if len(CACHE) >= max_entries:
        for k in sorted(CACHE, key=lambda k: CACHE[k].get('ts', 0))[:max(1, max_entries // 4)]:
            CACHE.pop(k, None)
    CACHE[key] = {'ts': time.time(), 'data': data}
    return data

def cache_clear(reason=""):
    """هر تغییری روی محصول/موجودی/فروش ویژه باید کش را پاک کند، وگرنه تَب تطبیق و
    محصولات تا ۲ دقیقه دادهٔ قدیمی نشان می‌دهند."""
    CACHE.clear()
    if reason:
        print(f"[cache] cleared: {reason}")

# ── تشخیص هوشمند ستون‌های CSV ─────────────────────────────────────────────
def norm(s):
    """نرمال‌سازی متن فارسی/عربی برای مقایسه یکسان"""
    s = str(s).strip()
    s = s.replace('\u064A', '\u06CC')  # ي عربی → ی فارسی
    s = s.replace('\u0643', '\u06A9')  # ك عربی → ک فارسی
    s = s.replace('\u06CC\u0020', '\u06CC')  # فاصله اضافی
    return s.lower()

# کلیدواژه‌ها برای هر ستون (پس از نرمال‌سازی)
COL_KW = {
    "code":  ["کد", "code", "sku", "شناسه کالا", "شماره کالا", "کدکالا"],
    "name":  ["نام کامل کالا", "نام کالا", "نام محصول", "نام", "عنوان کالا", "title", "name"],
    "index": ["شاخص کالا", "شاخص", "دسته‌بندی", "دسته بندی", "گروه", "category", "index"],
    "stock": ["موجودی", "موجودي", "stock", "تعداد موجود", "مقدار", "انبار",
              "تعداد", "inventory", "qty", "quantity"],
    "price": ["خرید نقدی", "خريد نقدي", "قیمت خرید", "قيمت خريد",
              "خرید", "خريد", "قیمت", "قيمت", "price", "مبلغ", "بها", "cost",
              "نرخ خرید", "نرخ"],
    "unit":  ["واحد", "unit", "واحد شمارش"],
    "type":  ["نوع کالا", "نوع", "type", "kind"],
}

# ستون‌هایی که بدون آن‌ها CSV قابل استفاده نیست
REQUIRED_COLS = ("code", "name", "stock", "price")
COL_TITLES = {
    "code": "کد کالا", "name": "نام کالا", "stock": "موجودی",
    "price": "قیمت خرید", "index": "شاخص/دسته", "unit": "واحد", "type": "نوع کالا",
}
# ستون‌هایی که هرگز نباید با تطبیق «شامل بودن» به فیلد دیگری نسبت داده شوند
COL_BLOCKLIST = {"code": ("بارکد", "barcode", "بار کد")}

class CsvFormatError(Exception):
    """ساختار فایل CSV برای این برنامه قابل استفاده نیست."""

def detect_columns(header):
    """
    هدر CSV را می‌گیرد و dict ایندکس‌ها را برمی‌گرداند.
    ترتیب تطبیق: اول تطبیق دقیق، بعد «شامل بودن» — تا مثلاً ستون «بارکد» به‌جای «کد»
    انتخاب نشود. دیگر از ایندکس‌های پیش‌فرض حدسی استفاده نمی‌شود، چون اگر ترتیب
    ستون‌های فایل عوض می‌شد، مقادیر اشتباه (مثلاً قیمت به‌جای موجودی) خوانده می‌شد.
    """
    cells = [norm(c) for c in header]
    found = {}
    used = set()

    def blocked(field, cell):
        return any(b in cell for b in COL_BLOCKLIST.get(field, ()))

    # پاس ۱: تطبیق دقیق
    for field, keywords in COL_KW.items():
        for kw in keywords:
            kw_n = norm(kw)
            for i, cell in enumerate(cells):
                if i in used or not cell or cell != kw_n:
                    continue
                if blocked(field, cell):
                    continue
                found[field] = i
                used.add(i)
                break
            if field in found:
                break

    # پاس ۲: تطبیق «شامل بودن» برای فیلدهای پیدا نشده
    for field, keywords in COL_KW.items():
        if field in found:
            continue
        for kw in keywords:
            kw_n = norm(kw)
            if not kw_n:
                continue
            for i, cell in enumerate(cells):
                if i in used or not cell or kw_n not in cell:
                    continue
                if blocked(field, cell):
                    continue
                found[field] = i
                used.add(i)
                break
            if field in found:
                break

    print(f"[CSV] header  : {header}")
    print(f"[CSV] detected: {found}")
    return found

def safe_int(raw):
    """تبدیل به عدد صحیح – مقاوم در برابر کاما، فاصله، ارقام فارسی"""
    s = str(raw).strip()
    # ارقام فارسی/عربی → انگلیسی
    tr = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')
    s = s.translate(tr)
    s = s.replace(',', '').replace('،', '').replace(' ', '').replace('\u200c', '')
    try:
        return int(float(s)) if s else 0
    except Exception:
        return 0

# ── CSV: خواندن اصلی ────────────────────────────────────────────────────────
def _decode_csv_bytes(raw_bytes):
    """بایت‌های فایل را با بهترین رمزگذاری ممکن به متن تبدیل می‌کند.
    نکته: cp1256/windows-1256 تک‌بایتی هستند و روی هر دنبالهٔ بایتی موفق می‌شوند
    (هیچ‌وقت UnicodeDecodeError نمی‌دهند)، پس باید آخرین گزینه باشند وگرنه
    فایل‌های UTF-8 واقعی به‌اشتباه با آن‌ها دیکود می‌شوند و خروجی ناخوانا می‌شود."""
    for enc in ('utf-8-sig', 'utf-8', 'cp1256'):
        try:
            return raw_bytes.decode(enc), enc
        except UnicodeDecodeError:
            continue
        except Exception:
            continue
    return raw_bytes.decode('cp1256', errors='replace'), 'cp1256'

def _detect_delimiter(content):
    sample = content[:8192]
    try:
        return csv.Sniffer().sniff(sample, delimiters=';,\t').delimiter
    except Exception:
        # اگر Sniffer مطمئن نبود، پرتکرارترین جداکنندهٔ سطر اول
        first_line = sample.splitlines()[0] if sample.splitlines() else sample
        counts = {d: first_line.count(d) for d in (';', ',', '\t')}
        best = max(counts, key=counts.get)
        return best if counts[best] else ';'

def parse_csv_meta(file_path):
    """CSV را می‌خواند و (products, meta) برمی‌گرداند.
    meta شامل هدر، ستون‌های تشخیص‌داده‌شده، رمزگذاری و تعداد سطرهاست.
    در صورت نبود ستون‌های ضروری CsvFormatError می‌دهد تا آپلود نامعتبر
    جای فایل سالم قبلی را نگیرد."""
    from pathlib import Path

    file_name = Path(file_path).name
    try:
        with open(file_path, 'rb') as f:
            raw_bytes = f.read()
    except FileNotFoundError:
        return [], {"filename": file_name, "missing": True}

    if not raw_bytes.strip():
        raise CsvFormatError("فایل CSV خالی است")

    content, encoding = _decode_csv_bytes(raw_bytes)
    content = content.lstrip('\ufeff')
    delimiter = _detect_delimiter(content)

    # io.StringIO (به‌جای split('\n')) تا فیلدهای چندخطی داخل "..." هم درست خوانده شوند
    reader = csv.reader(io.StringIO(content), delimiter=delimiter)
    rows = [r for r in reader if any((c or '').strip() for c in r)]
    if len(rows) < 2:
        raise CsvFormatError("فایل CSV فقط یک سطر (یا کمتر) دارد؛ هدر و حداقل یک کالا لازم است")

    header = [str(c).strip() for c in rows[0]]
    col_idx = detect_columns(header)
    missing = [COL_TITLES[k] for k in REQUIRED_COLS if k not in col_idx]
    if missing:
        raise CsvFormatError(
            "این ستون‌ها در هدر CSV پیدا نشدند: " + "، ".join(missing) +
            " | هدر خوانده‌شده: " + " ، ".join(h.strip() for h in header if h.strip())
        )

    min_cols = max(col_idx.values()) + 1
    products = []
    skipped = 0
    for row in rows[1:]:
        if len(row) < min_cols:
            skipped += 1
            continue

        code_raw = str(row[col_idx['code']]).strip()
        code = safe_int(code_raw)
        if not code:
            # ردیف‌های جمع/عنوان/خالی کد معتبر ندارند
            skipped += 1
            continue

        try:
            name = str(row[col_idx['name']]).strip()
            stock = safe_int(row[col_idx['stock']])
            price = safe_int(row[col_idx['price']]) / 10  # ریال → تومان
        except (ValueError, IndexError):
            skipped += 1
            continue

        products.append({
            'code': code,
            'name': name,
            'stock': stock,
            'price': price,
            'source_file': file_name,
        })

    meta = {
        "filename": file_name,
        "encoding": encoding,
        "delimiter": delimiter,
        "header": header,
        "columns": col_idx,
        "row_count": len(products),
        "skipped_rows": skipped,
        "parsed_at": time.time(),
    }
    return products, meta

def parse_csv(file_path):
    """سازگار با کدهای قبلی: فقط لیست کالاها را برمی‌گرداند.
    فایل نامعتبر/نبود فایل → لیست خالی (بدون کرش)."""
    try:
        products, _meta = parse_csv_meta(file_path)
        return products
    except CsvFormatError as e:
        print(f"[CSV] {file_path}: {e}")
        return []

# ── csv_diff ────────────────────────────────────────────────────────────────
def csv_diff(new_p):
    prev = jload(PREV_SNAPSHOT, None)
    if prev is None: return {"has_prev": False}
    pm = {p['code']: p for p in prev}
    nm = {p['code']: p for p in new_p}
    r  = {"has_prev": True, "new": [], "increased": [], "decreased": [],
          "price_changed": [], "removed": []}
    mapping = jload(MAPPING_FILE, {})
    for code, p in nm.items():
        mv  = mapping.get(str(code))
        pid = mv.get('product_id') if isinstance(mv, dict) else mv
        vid = mv.get('variation_id') if isinstance(mv, dict) else None
        ep  = {**p, "mapped_id": pid, "variation_id": vid}
        if code not in pm:
            r["new"].append(ep)
        else:
            os_, ns = pm[code]['stock'], p['stock']
            op, np_ = pm[code].get('price', 0), p.get('price', 0)
            if ns > os_: r["increased"].append({**ep, "old_stock": os_, "diff": ns - os_})
            elif ns < os_: r["decreased"].append({**ep, "old_stock": os_, "diff": os_ - ns})
            if np_ != op: r["price_changed"].append({**ep, "old_price": op, "price_diff": np_ - op})
    for code, p in pm.items():
        if code not in nm: r["removed"].append(p)
    return r

# ── routes ──────────────────────────────────────────────────────────────────
@app.route('/api/app-config')
def app_config():
    """تنظیمات غیرمحرمانه برای فرانت‌اند (آدرس سایت برای لینک‌های «مشاهده در سایت»)."""
    return jsonify({"site_base": SITE_BASE, "wc_url": WC_URL, "wp_username": WP_USERNAME})


@app.route('/')
def index(): return send_from_directory(APP_DIR, 'index.html')

@app.route('/logo.png')
def serve_logo():
    return send_from_directory(APP_DIR, 'logo.png') if os.path.exists(os.path.join(APP_DIR,'logo.png')) else ('',404)

@app.route('/font/<path:filename>')
def serve_font(filename):
    return send_from_directory(os.path.join(APP_DIR, 'font'), filename)

@app.route('/api/brands')
def get_brands(): return jsonify(jload(BRANDS_FILE, []))
@app.route('/api/brands', methods=['POST'])
def save_brands():
    data = request.get_json(silent=True)
    if not isinstance(data, list):
        return jsonify({"status": "error", "message": "دادهٔ برندها باید آرایه باشد"}), 400
    jsave(BRANDS_FILE, data)
    return jsonify({"status":"success"})
@app.route('/api/custom-categories')
def get_custom_cats(): return jsonify(jload(CUSTOM_CATS, []))
@app.route('/api/custom-categories', methods=['POST'])
def save_custom_cats():
    data = request.get_json(silent=True)
    if not isinstance(data, list):
        return jsonify({"status": "error", "message": "دادهٔ دسته‌ها باید آرایه باشد"}), 400
    jsave(CUSTOM_CATS, data)
    return jsonify({"status":"success"})

@app.route('/api/get-mapping')
def get_mapping(): return jsonify(jload(MAPPING_FILE, {}))
@app.route('/api/save-mapping', methods=['POST'])
def save_mapping():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status":"error","message":"دادهٔ mapping باید آبجکت باشد"}), 400
    # اعتبارسنجی ساده: هر مقدار باید عدد یا {product_id,...} باشد
    clean = {}
    for code, val in data.items():
        if isinstance(val, dict):
            pid = val.get("product_id") or val.get("id")
            if not pid:
                continue
            clean[str(code)] = {
                "product_id": pid,
                "variation_id": val.get("variation_id") or None,
                "display_name": val.get("display_name", ""),
            }
        elif val:
            clean[str(code)] = val
    old_mapping = jload(MAPPING_FILE, {})
    if isinstance(old_mapping, dict) and old_mapping:
        try:
            jsave(MAPPING_FILE + ".bak", old_mapping)
        except Exception as e:
            print(f"mapping backup: {e}")
    jsave(MAPPING_FILE, clean)
    return jsonify({"status":"success", "count": len(clean)})

@app.route('/api/csv-columns')
def csv_columns():
    data = jload(CSV_COLS_FILE, None)
    if not data:
        return jsonify({"message":"هنوز CSV آپلود نشده"})
    return jsonify(data)

@app.route('/api/csv-state')
def csv_state(): return jsonify(jload(CSV_STATE_FILE, {"source_filename":"", "uploaded_at":None, "diff":None}))

@app.route('/api/csv-diff')
def csv_diff_report(): return jsonify(jload(CSV_DIFF_FILE, {"diff": None, "ts": None, "fname": ""}))

@app.route('/api/sync-log', methods=['GET', 'POST'])
def mapping_sync_log():
    if request.method == 'POST':
        jsave(SYNC_LOG_FILE, request.json)
        return jsonify({"status": "success"})
    return jsonify(jload(SYNC_LOG_FILE, []))
@app.route('/api/csv-state', methods=['POST'])
def save_csv_state():
    jsave(CSV_STATE_FILE, request.json or {})
    return jsonify({"status":"success"})

@app.route('/api/products')
def api_products():
    mapping     = jload(MAPPING_FILE, {})
    drafts      = jload(DRAFTS_FILE, [])
    # کدها در پیش‌نویس‌ها گاهی رشته و گاهی عدد ذخیره شده‌اند؛ مقایسه باید متنی باشد
    draft_codes = {str(d.get('mahak_code') or d.get('sku') or '').strip() for d in drafts if isinstance(d, dict)}
    products    = parse_csv(PRODUCTS_CSV)
    for p in products:
        attach_mapping(p, mapping)
        p['has_local_draft'] = str(p['code']) in draft_codes
    return jsonify({"products": products, "total": len(products)})

@app.route('/api/upload-csv', methods=['POST'])
def upload_csv():
    try:
        if 'file' not in request.files:
            return jsonify({"status":"error","message":"فایلی ارسال نشده"}), 400
        f = request.files['file']
        if not f.filename.lower().endswith('.csv'):
            return jsonify({"status":"error","message":"فرمت باید CSV باشد"}), 400

        # ۱) فایل جدید در مسیر موقت ذخیره و «اعتبارسنجی» می‌شود.
        #    قبلاً فایل مستقیم روی file1.csv نوشته می‌شد؛ اگر کاربر اشتباهاً فایل
        #    نامربوط آپلود می‌کرد، لیست کالاها و مبنای سینک کاملاً از بین می‌رفت.
        tmp_path = PRODUCTS_CSV + ".upload"
        f.save(tmp_path)
        try:
            new_p, csv_meta = parse_csv_meta(tmp_path)
        except CsvFormatError as e:
            try:
                os.remove(tmp_path)
            except Exception:
                pass
            return jsonify({"status": "error", "message": f"فایل CSV پذیرفته نشد: {e}"}), 400
        if not new_p:
            try:
                os.remove(tmp_path)
            except Exception:
                pass
            return jsonify({"status": "error", "message": "هیچ کالای معتبری در فایل CSV پیدا نشد؛ فایل قبلی حفظ شد"}), 400

        # ۲) حالا که فایل سالم است، اسنپ‌شات قبلی گرفته و فایل جدید جایگزین می‌شود
        if os.path.exists(PRODUCTS_CSV):
            jsave(PREV_SNAPSHOT, parse_csv(PRODUCTS_CSV))
        os.replace(tmp_path, PRODUCTS_CSV)

        _state = jload(CSV_STATE_FILE, {})
        _state.update({
        "source_filename": f.filename,
        "uploaded_at": time.time(),
        "saved_as": os.path.basename(PRODUCTS_CSV),
        "row_count": len(new_p),
        "encoding": csv_meta.get("encoding"),
        })
        csv_meta["filename"] = f.filename          # نام اصلی فایل کاربر (نه مسیر موقت)
        csv_meta["saved_as"] = os.path.basename(PRODUCTS_CSV)
        jsave(CSV_STATE_FILE, _state)
        # ستون‌های تشخیص‌داده‌شده را ذخیره کن (قبلاً CSV_COLS_FILE هیچ‌وقت نوشته نمی‌شد
        # و /api/csv-columns همیشه می‌گفت «هنوز CSV آپلود نشده»)
        jsave(CSV_COLS_FILE, csv_meta)
        cache_clear("upload-csv")

        # new_p را از فایل نهایی می‌خوانیم (منبع حقیقت همان فایل ذخیره‌شده است)
        new_p = parse_csv(PRODUCTS_CSV)
        diff = csv_diff(new_p)
        jsave(CSV_DIFF_FILE, {"diff": diff, "ts": time.time(), "fname": f.filename})

        # فقط کالاهایی که موجودی‌شان واقعاً نسبت به CSV قبلی تغییر کرده (یا کالای تازه‌اند)
        # باید سینک شوند؛ کالاهای بدون تغییر یا فقط با تغییر قیمت نباید دوباره موجودی‌شان
        # به ووکامرس فرستاده شود (سینک بی‌مورد و کند برای صدها کالای دست‌نخورده).
        if diff.get('has_prev'):
            changed_codes = {p.get('code') for p in (diff.get('new', []) + diff.get('increased', []) + diff.get('decreased', []))}
            products_to_sync = [p for p in new_p if p.get('code') in changed_codes]
        else:
            # اولین آپلود (نسخهٔ قبلی برای مقایسه وجود ندارد) → همه سینک شوند
            products_to_sync = new_p

        # شروع sync در background با Celery
        # تلاش برای اجرای async از طریق Celery/Redis؛ در صورت نبود ماژول tasks یا Broker،
        # به‌جای اجرای همگام و مسدودکننده (که برای صدها کالای متصل چند دقیقه طول می‌کشد
        # و درخواست HTTP را کاملاً فریز می‌کند)، sync در یک ترد پس‌زمینه اجرا می‌شود و
        # پاسخ آپلود فوراً برمی‌گردد. فرانت‌اند وضعیت را از /api/upload-sync-status می‌خواند.
        report = None
        sync_mode, task_id = start_csv_sync(products_to_sync)

        # پاسخ فوری
        sync_word = {"async": "sync در پس‌زمینه (Celery) شروع شد", "background": "sync در پس‌زمینه شروع شد؛ وضعیت از /api/upload-sync-status قابل پیگیری است"}.get(sync_mode, "sync انجام شد")
        msg = f"{len(new_p)} کالا لود شد. {len(products_to_sync)} کالا نیاز به sync موجودی داشتند؛ {sync_word}."
        return jsonify({
            "status": "success",
            "count": len(new_p),
            "sync_count": len(products_to_sync),
            "message": msg,
            "diff": diff,
            "task_id": task_id,
            "sync_mode": sync_mode,
            "sync_report": report,
            "source_filename": f.filename,
            "csv_state": jload(CSV_STATE_FILE, {}),
            "csv_columns": jload(CSV_COLS_FILE, {})
        })
    except Exception as e:
        # هر خطای پیش‌بینی‌نشده‌ای این‌جا گرفته می‌شود تا به‌جای صفحه خام 500،
        # پیام دقیق به فرانت‌اند برگردد و جزئیات کامل در کنسول سرور چاپ شود.
        print("❌ /api/upload-csv failed:\n" + traceback.format_exc())
        return jsonify({"status": "error", "message": f"خطا در پردازش فایل: {e}"}), 500

@app.route('/api/upload-sync-status')
def upload_sync_status():
    """وضعیت sync پس‌زمینه‌ای که بعد از آپلود CSV (بدون Celery) شروع می‌شود؛ فرانت‌اند
    این را poll می‌کند تا به‌جای فریز شدن، پیشرفت واقعی (مثلاً ۴۵ از ۳۱۷) را نشان دهد."""
    return jsonify(jload(UPLOAD_SYNC_STATUS_FILE, {"status": "idle"}))

@app.route('/api/sync-status/<task_id>', methods=['GET'])
def sync_status(task_id):
    """
    بررسی وضعیت یک تسک Celery
    """
    # import داخل تابع برای جلوگیری از circular import
    try:
        from celery.result import AsyncResult
        from celery_app import celery
    except Exception as e:
        return jsonify({"status": "error",
                        "message": f"Celery در این نصب فعال نیست ({e})؛ سینک در ترد پس‌زمینه انجام می‌شود"}), 503

    task = AsyncResult(task_id, app=celery)
    
    if task.state == 'PENDING':
        response = {"status": "pending", "message": "در صف انتظار"}
    elif task.state == 'PROGRESS':
        response = {"status": "progress", "message": "در حال پردازش"}
    elif task.state == 'SUCCESS':
        response = {"status": "success", "result": task.result}
    elif task.state == 'FAILURE':
        response = {"status": "error", "message": str(task.info)}
    else:
        response = {"status": task.state}
    
    return jsonify(response)

def wc_get_all(endpoint, params=None, max_pages=20):
    params = dict(params or {})
    params.setdefault("per_page", 100)
    all_items = []
    page = 1
    while page <= max_pages:
        params["page"] = page
        resp = wc().get(endpoint, params=params)
        data = resp.json()
        if not isinstance(data, list):
            break
        all_items.extend(data)
        total_pages = int(resp.headers.get("X-WP-TotalPages", page) or page)
        if page >= total_pages or not data:
            break
        page += 1
    return all_items

def meta_value(item, key, default=''):
    for meta in item.get('meta_data', []) or []:
        if meta.get('key') == key:
            return meta.get('value', default)
    return default

def product_special_sale(product):
    return str(meta_value(product, '_is_special_sale', '')).lower() in ('yes', '1', 'true', 'on')

def product_seo_meta(product):
    return {
        'focus_keyword': meta_value(product, 'rank_math_focus_keyword', ''),
        'seo_title': meta_value(product, 'rank_math_title', ''),
        'seo_description': meta_value(product, 'rank_math_description', ''),
        'delivery_time': meta_value(product, '_delivery_time', ''),
    }

# نشانه‌ی «واکشی واریانت‌ها ناموفق بود» در دیکشنری prefetch (برای تفکیک از لیست خالی واقعی)
_VARIATIONS_FETCH_FAILED = object()

def fetch_variations_batch(product_ids, per_page=100, max_pages=10):
    """واریانت‌های چند محصول متغیر را موازی می‌گیرد (به‌جای یکی‌یکی و پشت‌سرهم) تا صفحاتی
    با چند محصول متغیر به‌جای چند round-trip متوالی به ووکامرس، فقط یک دور موازی بخورند."""
    result = {}
    if not product_ids:
        return result
    def _fetch(pid):
        try:
            return pid, wc_get_all(f"products/{pid}/variations", max_pages=max_pages)
        except Exception as e:
            print(f"variations {pid}: {e}")
            return pid, _VARIATIONS_FETCH_FAILED
    with ThreadPoolExecutor(max_workers=min(8, len(product_ids))) as ex:
        for pid, vars_ in ex.map(_fetch, product_ids):
            result[pid] = vars_
    return result

def normalize_site_product(p, prefetched_variations=None):
    variations=[]
    category_ids=[c['id'] for c in p.get('categories',[])]

    if p.get('type')=='variable':
        stk='متغیر'
        try:
            if prefetched_variations is not None:
                vars_ = prefetched_variations.get(p['id'], _VARIATIONS_FETCH_FAILED)
                if vars_ is _VARIATIONS_FETCH_FAILED:
                    raise RuntimeError('prefetch failed')
            else:
                vars_=wc_get_all(f"products/{p['id']}/variations", max_pages=10)
            if isinstance(vars_,list):
                for v in vars_:
                    attr_str=', '.join([f"{a.get('name','')}: {a.get('option','')}" for a in v.get('attributes',[])])
                    vstk=v.get('stock_quantity') if v.get('manage_stock') else (1 if v.get('stock_status')=='instock' else 0)
                    vp = variation_payload(p, v)
                    vp["name"] = vp.get("variation_name") or attr_str or f"متغیر #{v['id']}"
                    variations.append(vp)
        except Exception as e:
            print(f"variations {p.get('id')}: {e}")
    elif p.get('manage_stock'):
        stk=p.get('stock_quantity') or 0
    else:
        stk=1 if p.get('stock_status')=='instock' else 0
    
    # ✅ return باید بیرون از if/elif/else باشه
    return {
        "id": p['id'],
        "name": p['name'],
        "sku": p.get('sku') or f"ID-{p['id']}",
        "type": p['type'],
        "price": p.get('regular_price','0'),
        "sale_price": p.get('sale_price',''),
        "stock": stk,
        "manage_stock": bool(p.get('manage_stock')),
        "stock_status": p.get('stock_status',''),
        "status": p.get('status','draft'),
        "description": p.get('description',''),
        "short_description": p.get('short_description',''),
        "special_sale": product_special_sale(p),
        "seo": product_seo_meta(p),
        "category_ids": category_ids,
        "images": [{"id":img.get("id"),"src":img.get("src"),"alt":img.get("alt","")} for img in p.get("images",[])],
        "attributes": [{"id":a.get("id",0),"name":a.get("name",""),"options":a.get("options",[]),"visible":bool(a.get("visible",True)),"variation":bool(a.get("variation",False))} for a in p.get("attributes",[])],
        "default_attributes": [{"name":d.get("name",""),"option":d.get("option","")} for d in p.get("default_attributes",[])],
        "variations": variations
    }



def fetch_products_with_fallback(params):
    """محصولات یک صفحه را می‌گیرد. اگر صفحهٔ اولِ بدون فیلتر خالی بود (بعضی نصب‌های
    ووکامرس با status=any نتیجه نمی‌دهند) همهٔ وضعیت‌ها را جدا می‌گیرد.
    نکته: قبلاً این fallback برای هر صفحهٔ خالی (حتی صفحهٔ ۹۹۹ یا صفحهٔ دوم یک فروشگاه
    با یک صفحه محصول) هم اجرا می‌شد و صدها درخواست اضافه می‌زد."""
    resp=wc().get("products",params=params)
    items=resp.json()
    if not isinstance(items, list):
        raise RuntimeError(items.get('message', str(items)) if isinstance(items, dict) else str(items))
    try:
        tp=int(resp.headers.get('X-WP-TotalPages',1) or 1)
    except (TypeError, ValueError):
        tp=1
    try:
        tot=int(resp.headers.get('X-WP-Total',len(items)) or len(items))
    except (TypeError, ValueError):
        tot=len(items)
    has_filter = bool(params.get('search') or params.get('category')) or params.get('status') not in (None,'','any')
    if items or has_filter or int(params.get('page', 1) or 1) > 1:
        return items,tp,tot
    seen={}
    for product_status in ('publish','draft','pending','private'):
        for item in wc_get_all("products", {"status":product_status}, max_pages=30):
            seen[item.get('id')]=item
    fallback_items=list(seen.values())
    return fallback_items,1,len(fallback_items)

@app.route('/api/site-categories')
def site_categories():
    try:
        cached = cache_get('site_categories', ttl=600)
        if cached is not None:
            return jsonify(cached)
        cats = wc_get_all("products/categories", {"hide_empty": False}, max_pages=30)
        return jsonify(cache_set('site_categories', [{"id":c['id'],"name":c['name'],"parent":c.get('parent',0)} for c in cats]))
    except Exception as e:
        print(f"categories error: {e}")
        return jsonify({"status":"error","message":str(e),"categories":[]}), 502

@app.route('/api/site-brands')
def site_brands():
    for ep in ("products/brands","product_brand"):
        try:
            b = wc().get(ep, params={"per_page":100}).json()
            if isinstance(b, list): return jsonify([{"id":x["id"],"name":x["name"],"slug":x.get("slug","")} for x in b])
        except: pass
    return jsonify([])

@app.route('/api/site-products')
def site_products():
    cat=request.args.get('category_id',''); q=request.args.get('search','')
    try:
        pg=max(1, int(request.args.get('page', 1)))
        pp=min(max(1, int(request.args.get('per_page', 20))), 100)
    except (TypeError, ValueError):
        pg, pp = 1, 20
    status=request.args.get('status','any')
    prm={"page":pg,"per_page":pp}
    if cat: prm["category"]=cat
    if q:   prm["search"]=q
    if status and status!='any': prm["status"]=status
    try:
        items,tp,tot=fetch_products_with_fallback(prm)
        variable_ids=[p['id'] for p in items if p.get('type')=='variable']
        prefetched=fetch_variations_batch(variable_ids)
        result=[normalize_site_product(p, prefetched) for p in items]
        return jsonify({"status":"success","products":result,"total_pages":tp,"total_products":tot,"current_page":pg,
                        "debug":{"requested":prm,"raw_count":len(items),"returned_count":len(result)}})
    except Exception as e:
        print(f"products error: {e}")
        return jsonify({"status":"error","message":str(e),"products":[],"total_pages":1,"current_page":1,"total_products":0}), 502

@app.route('/api/site-products-flat')
def site_products_flat():
    try:
        try:
            page = max(1, int(request.args.get('page', 1)))
            per_page = min(max(1, int(request.args.get('per_page', 20))), 50)
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "page/per_page نامعتبر است",
                            "products": [], "has_more": False}), 400
        search = request.args.get('search', '').strip()
        category_id = request.args.get('category_id', '').strip()
        include_variations = request.args.get('include_variations', '0') == '1'

        params = {"page": page, "per_page": per_page, "status": "any"}
        if search: params["search"] = search
        if category_id: params["category"] = category_id

        cache_key = ('site_products_flat', page, per_page, search, category_id, include_variations)
        cached = cache_get(cache_key, ttl=120 if not search else 45)
        if cached is not None:
            return jsonify(cached)

        resp = wc().get("products", params=params)
        items = resp.json()
        if not isinstance(items, list):
            raise RuntimeError(items.get('message', str(items)) if isinstance(items, dict) else str(items))

        total_pages = int(resp.headers.get('X-WP-TotalPages', 1) or 1)
        total_products = int(resp.headers.get('X-WP-Total', len(items)) or len(items))

        # واکشی واریانت‌های همه محصولات متغیر این صفحه به‌صورت موازی (به‌جای یکی‌یکی
        # و پشت‌سرهم) تا صفحاتی با چند محصول متغیر منتظر چند round-trip متوالی نمانند.
        variable_ids = [p['id'] for p in items if p.get('type') == 'variable'] if include_variations else []
        prefetched_vars = {}
        if variable_ids:
            def _fetch_flat_variations(pid):
                try:
                    return pid, wc().get(f"products/{pid}/variations", params={"per_page": 50}).json()
                except Exception as e:
                    print(f"flat variations {pid}: {e}")
                    return pid, _VARIATIONS_FETCH_FAILED
            with ThreadPoolExecutor(max_workers=min(8, len(variable_ids))) as ex:
                prefetched_vars = dict(ex.map(_fetch_flat_variations, variable_ids))

        flat = []
        for p in items:
            category_ids = [c.get('id') for c in p.get('categories', []) if c.get('id')]
            if p.get('type') == 'variable':
                if include_variations:
                    vars_ = prefetched_vars.get(p['id'], _VARIATIONS_FETCH_FAILED)
                    if vars_ is not _VARIATIONS_FETCH_FAILED:
                        if isinstance(vars_, list) and vars_:
                            for v in vars_:
                                flat.append(variation_payload(p, v))
                        else:
                            flat.append({
                                "id": p.get('id'), "name": p.get('name',''), "sku": p.get('sku') or f"ID-{p.get('id')}",
                                "type": p.get('type','simple'), "price": p.get('regular_price','0'), "sale_price": p.get('sale_price',''),
                                "stock": 'متغیر', "manage_stock": bool(p.get('manage_stock')), "stock_status": p.get('stock_status',''),
                                "status": p.get('status',''), "description": p.get('description',''), "short_description": p.get('short_description',''),
                                "special_sale": product_special_sale(p), "seo": product_seo_meta(p), "category_ids": category_ids, "variation_id": None,
                                "selectable": False, "syncable": False,
                            })
                continue
            if p.get('manage_stock'):
                stock = p.get('stock_quantity') or 0
            else:
                stock = 1 if p.get('stock_status') == 'instock' else 0
            flat.append({
                "id": p.get('id'), "name": p.get('name',''), "sku": p.get('sku') or f"ID-{p.get('id')}",
                "type": p.get('type','simple'), "price": p.get('regular_price','0'), "sale_price": p.get('sale_price',''),
                "stock": stock, "manage_stock": bool(p.get('manage_stock')), "stock_status": p.get('stock_status',''),
                "status": p.get('status',''), "description": p.get('description',''), "short_description": p.get('short_description',''), "special_sale": product_special_sale(p), "seo": product_seo_meta(p), "category_ids": category_ids, "variation_id": None,
                "selectable": True, "syncable": True,
            })

        return jsonify(cache_set(cache_key, {
            "status":"success", "products":flat, "page":page, "per_page":per_page,
            "total_pages":total_pages, "total_products":total_products, "has_more":page < total_pages,
        }))
    except Exception as e:
        print(f"flat products error: {e}")
        return jsonify({"status":"error","message":str(e),"products":[],"has_more":False}),502

@app.route('/api/site-product-variations/<int:pid>')
def site_product_variations(pid):
    try:
        cached = cache_get(('site_product_variations', pid), ttl=300)
        if cached is not None:
            return jsonify(cached)
        vars_=wc().get(f"products/{pid}/variations",params={"per_page":100}).json()
        if not isinstance(vars_, list):
            msg = vars_.get('message', str(vars_)) if isinstance(vars_, dict) else str(vars_)
            return jsonify({"status":"error","message":msg,"variations":[]}), 502
        result=[]
        for v in vars_:
            attr_str=', '.join([f"{a['name']}: {a['option']}" for a in v.get('attributes',[])])
            stk=v.get('stock_quantity') if v.get('manage_stock') else (1 if v.get('stock_status')=='instock' else 0)
            result.append({"id":v['id'],"attr_str":attr_str or f"واریانت #{v['id']}",
                "attributes":v.get('attributes',[]),"stock":stk or 0,"price":v.get('regular_price','0'),
                "sku":v.get('sku') or f"VAR-{v['id']}","stock_status":v.get('stock_status','')})
        return jsonify(cache_set(('site_product_variations', pid), result))
    except Exception as e: print(f"variations error: {e}"); return jsonify([])

@app.route('/api/wc-attributes')
def wc_attributes():
    try:
        attrs=wc().get("products/attributes",params={"per_page":100}).json()
        return jsonify([{"id":a['id'],"name":a['name'],"slug":a['slug']} for a in attrs])
    except: return jsonify([])

@app.route('/api/wc-attribute-terms/<int:attr_id>')
def wc_attribute_terms(attr_id):
    try:
        terms=wc().get(f"products/attributes/{attr_id}/terms",params={"per_page":100}).json()
        return jsonify([{"id":t['id'],"name":t['name'],"slug":t.get('slug','')} for t in terms])
    except: return jsonify([])

@app.route('/api/upload-image', methods=['POST'])
def upload_image():
    if 'file' not in request.files: return jsonify({"status":"error","message":"فایلی ارسال نشده"}),400
    if not WP_USERNAME or not WP_APP_PASSWORD:
        return jsonify({"status":"error","message":"برای آپلود عکس باید WP_USERNAME و WP_APP_PASSWORD در app.py تنظیم شوند (نه Consumer Key/Secret ووکامرس). به کامنت بالای فایل مراجعه کنید."}),400
    f=request.files['file']; alt=request.form.get('alt','')
    try:
        data=f.read()
        # نکته مهم: هدرهای HTTP باید latin-1 باشند. اگر اسم فایل فارسی/غیرلاتین باشد
        # (مثلاً «عکس محصول.jpg»)، ارسال مستقیمش در Content-Disposition باعث
        # UnicodeEncodeError و کرش کل درخواست می‌شود. برای همین نام فایل را
        # به یک نام امن (فقط حروف/عدد لاتین) تبدیل می‌کنیم؛ محتوای تصویر تغییری نمی‌کند.
        from werkzeug.utils import secure_filename
        ext = os.path.splitext(f.filename or '')[1] or '.jpg'
        safe_name = secure_filename(os.path.splitext(f.filename or '')[0]) or 'image'
        safe_filename = f"{safe_name}{ext}"
        headers={'Content-Disposition':f'attachment; filename="{safe_filename}"','Content-Type':f.mimetype or 'image/jpeg'}
        # نکته: اینجا باید یوزرنیم/گذرواژهٔ برنامهٔ وردپرس استفاده شود، نه Consumer Key/Secret
        # ووکامرس، چون این‌ها فقط برای wp-json/wc/v3 معتبرند نه wp-json/wp/v2.
        r=requests.post(f"{WC_URL}/wp-json/wp/v2/media",data=data,headers=headers,auth=(WP_USERNAME,WP_APP_PASSWORD),verify=False,timeout=60)
        js=r.json()
        if r.status_code not in (200,201) or 'id' not in js:
            return jsonify({"status":"error","message":js.get('message','خطا در آپلود')}),400
        if alt:
            try: requests.post(f"{WC_URL}/wp-json/wp/v2/media/{js['id']}",json={"alt_text":alt},auth=(WP_USERNAME,WP_APP_PASSWORD),verify=False,timeout=30)
            except: pass
        return jsonify({"status":"success","id":js['id'],"src":js.get('source_url',''),"alt":alt})
    except Exception as e: return jsonify({"status":"error","message":str(e)}),500

@app.route('/api/update-site-product', methods=['POST'])
def update_site_product():
    d = request.get_json(silent=True) or {}
    pid = d.get('id'); vid = d.get('variation_id')
    if not pid:
        return jsonify({"status": "error", "message": "شناسه محصول ارسال نشده"}), 400
    upd = {}
    var_errors = []
    manage_stock_flag = d.get('manage_stock')
    if manage_stock_flag is False:
        # مدیریت موجودی خاموش: به‌جای عدد دقیق، فقط وضعیت کلی (موجود/ناموجود/پیش‌سفارش) ثبت می‌شود
        upd.update({"manage_stock": False})
        if d.get('stock_status'):
            upd['stock_status'] = d.get('stock_status')
    elif d.get('stock') is not None and str(d.get('stock')).strip() != '':
        try:
            stock_value = int(float(d.get('stock', 0)))
            upd.update({"manage_stock":True,"stock_quantity":stock_value,
                        "stock_status":"instock" if stock_value>0 else "outofstock","backorders":"no"})
        except (TypeError, ValueError):
            pass
    if d.get('name'): upd['name']=d['name']
    if d.get('price') is not None: upd['regular_price']=str(d.get('price') or '')
    if d.get('sale_price') is not None: upd['sale_price']=str(d.get('sale_price') or '')
    if d.get('status'): upd['status']=d['status']

    if not vid:
        if d.get('description') is not None: upd['description']=d.get('description') or ''
        if d.get('short_description') is not None: upd['short_description']=d.get('short_description') or ''
        default_attrs = d.get('default_attributes')
        if isinstance(default_attrs, list):
            upd['default_attributes'] = resolve_default_attributes_for_save(default_attrs)
        
        images = d.get('images')
        if isinstance(images, list):
            clean = []
            for img in images:
                if not isinstance(img, dict):
                    continue
                item = {}
                if img.get('id'):
                    item['id'] = img['id']
                elif img.get('src'):
                    item['src'] = img['src']
                else:
                    continue
                if img.get('alt'):
                    item['alt'] = img['alt']
                clean.append(item)
            # قرارداد امنیتی: آرایه‌ی خالی هرگز به‌تنهایی تصاویر را حذف نمی‌کند.
            # حذف کامل گالری فقط با فلگ صریح clear_images=True انجام می‌شود.
            if clean:
                upd['images'] = clean          # عضو اول = شاخص، بقیه = گالری
            elif d.get('clear_images') is True:
                upd['images'] = []             # حذف عمدی و صریح همه‌ی تصاویر
            # در غیر این صورت images دست‌نخورده باقی می‌ماند (نادیده گرفته می‌شود)


        attributes = d.get('attributes')
        if isinstance(attributes, list):
            upd['attributes'] = attributes
        # ─────────────────────────────────────────────────────────────────
        # Handle bulk variations update (create + update)
        # ─────────────────────────────────────────────────────────────────
        variations = d.get('variations')
        if isinstance(variations, list) and variations:
            for var in variations:
                if not isinstance(var, dict):
                    continue
                var_id = var.get('id')
                var_upd = {}
                try:
                    if var.get('manage_stock') is False:
                        var_upd['manage_stock'] = False
                        if var.get('stock_status'):
                            var_upd['stock_status'] = var.get('stock_status')
                    elif var.get('stock_quantity') is not None:
                        var_upd['manage_stock'] = True
                        var_upd['stock_quantity'] = safe_int(var.get('stock_quantity'))
                    if var.get('price'):
                        var_upd['regular_price'] = str(var['price'])
                    if 'sale_price' in var:
                        var_upd['sale_price'] = str(var['sale_price']) if var['sale_price'] else ''
                    if var.get('sku'):
                        var_upd['sku'] = str(var['sku'])
                    if var.get('status'):
                        var_upd['status'] = var['status']
                except Exception as e:
                    var_errors.append({"variation_id": var_id, "message": str(e)})
                    continue

                try:
                    if var_id:
                        # به‌روزرسانی واریانت موجود
                        resp_v = wc().put(f"products/{pid}/variations/{var_id}", var_upd)
                    else:
                        # ساخت واریانت جدید — نیاز به attributes دارد
                        attrs = var.get('attributes') or []
                        if attrs:
                            var_upd['attributes'] = attrs
                        resp_v = wc().post(f"products/{pid}/variations", var_upd)
                    body_v = resp_v.json()
                    if getattr(resp_v, 'status_code', 200) >= 400 or (isinstance(body_v, dict) and body_v.get('code')):
                        var_errors.append({
                            "variation_id": var_id,
                            "message": body_v.get('message', 'خطا در ذخیره واریانت') if isinstance(body_v, dict) else str(body_v),
                        })
                except Exception as e:
                    print(f"⚠️ Failed to save variation {var_id}: {e}")
                    var_errors.append({"variation_id": var_id, "message": str(e)})


        # ─────────────────────────────────────────────────────────────────
        # Handle default variation
        # ─────────────────────────────────────────────────────────────────
        default_var_id = d.get('default_variation_id')
        if default_var_id:
            try:
                # Fetch the chosen variation's attributes
                var_resp = wc().get(f"products/{pid}/variations/{default_var_id}")
                var_data = var_resp.json()
                
                # Extract attributes and set as default
                default_attrs = []
                for attr in var_data.get('attributes', []):
                    default_attrs.append({
                        'id': attr.get('id', 0),
                        'name': attr.get('name', ''),
                        'option': attr.get('option', '')
                    })
                
                if default_attrs:
                    upd['default_attributes'] = resolve_default_attributes_for_save(default_attrs)
            except Exception as e:
                print(f"⚠️ Failed to set default variation {default_var_id}: {e}")

    meta=[]
    if d.get('special_sale') is not None:
        meta.append({"key":"_is_special_sale","value":"yes" if d.get('special_sale') else "no"})
    seo=d.get('seo') or {}
    meta_map={
        'focus_keyword':'rank_math_focus_keyword',
        'seo_title':'rank_math_title',
        'seo_description':'rank_math_description',
        'delivery_time':'_delivery_time',
    }
    for src,key in meta_map.items():
        if src in seo:
            meta.append({"key": key, "value": seo.get(src) or ''})
    if meta:
        upd['meta_data'] = meta
    
    try:
        resp = wc().put(f"products/{pid}/variations/{vid}", upd) if vid else wc().put(f"products/{pid}", upd)
        js = resp.json()
        if getattr(resp, 'status_code', 200) >= 400 or (isinstance(js, dict) and js.get('code')):
            return jsonify({"ok": False, "error": js.get('message', str(js))}), 400
        
        cache_clear("update-site-product")
        if var_errors:
            return jsonify({"status":"success","product":js,"variation_errors":var_errors,
                            "message": f"محصول ذخیره شد اما {len(var_errors)} واریانت ذخیره نشد"})
        return jsonify({"status":"success","product":js})
    except Exception as e: return jsonify({"status":"error","message":str(e)}),500



@app.route('/api/get-site-product/<int:product_id>', methods=['GET'])
def get_site_product(product_id):
    """دریافت جزئیات محصول + variations از ووکامرس"""
    try:
        prod = wc().get(f"products/{product_id}").json()
        
        # اگر محصول متغیر است، variations را هم بگیر
        # نکته: قبلاً برای هر واریانت یک درخواست جدا زده می‌شد (N+1)؛ برای محصولی با
        # ۵۰ واریانت یعنی ۵۰ رفت‌وبرگشت به ووکامرس و تایم‌اوت/خطای ۵۰۰. حالا یک‌جا.
        if prod.get('type') == 'variable':
            variations_data = []
            default_attrs = prod.get('default_attributes', []) or []
            default_map = build_default_attrs_acceptable_map(default_attrs) if default_attrs else {}
            all_vars = wc_get_all(f"products/{product_id}/variations", max_pages=10)
            for var in all_vars:
                if not isinstance(var, dict) or not var.get('id'):
                    continue
                # نکته مهم: وقتی «مدیریت موجودی» برای این واریانت خاموش است، ووکامرس
                # مقدار stock_quantity را null برمی‌گرداند (نه اینکه کلید را حذف کند)،
                # پس var.get('stock_quantity', 0) هیچ‌وقت به این حالت نمی‌رسد و None را
                # عیناً برمی‌گرداند که در فرانت‌اند به صفر تبدیل می‌شود و گمراه‌کننده است.
                if var.get('manage_stock'):
                    stock_qty = var.get('stock_quantity')
                    if stock_qty is None:
                        stock_qty = 0
                else:
                    # موجودی از روی وضعیت کلی واریانت تخمین زده می‌شود
                    stock_qty = 1 if var.get('stock_status') == 'instock' else 0

                # تشخیص اینکه آیا این واریانت همان «واریانت پیش‌فرض» تعیین‌شده در ووکامرسه
                # (با در نظر گرفتن تفاوت اسلاگ/نام بین default_attributes و attributes واریانت)
                attrs = var.get('attributes', []) or []
                is_default = False
                if default_map and attrs:
                    matched = 0
                    for a in attrs:
                        a_key = str(a.get('id') or a.get('name') or '').lower()
                        a_opt = str(a.get('option') or '').lower()
                        if a_key in default_map and a_opt in default_map[a_key]:
                            matched += 1
                    is_default = matched > 0 and matched == len(default_map)

                variations_data.append({
                    'id': var['id'],
                    'sku': var.get('sku', ''),
                    'price': var.get('regular_price', ''),
                    'sale_price': var.get('sale_price', ''),
                    'stock_quantity': stock_qty,
                    'manage_stock': bool(var.get('manage_stock')),
                    'stock_status': var.get('stock_status', ''),
                    'status': var.get('status', 'publish'),
                    'attributes': attrs,
                    'is_default_variation': is_default,
                    'name': ' - '.join([a['option'] for a in attrs])
                })
            prod['variations'] = variations_data
        
        return jsonify(prod)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/sync-selected', methods=['POST'])
def sync_selected():
    data = request.get_json(silent=True) or {}
    items = data.get('products', [])
    if not isinstance(items, list):
        return jsonify({"status":"error","message":"products باید آرایه باشد"}),400
    w=wc(); updated=0; failed=[]; skipped=[]; synced=[]
    for p in items:
        if not isinstance(p, dict):
            continue
        if p.get('stock') is None:
            failed.append({"code":p.get("code"),"name":p.get("name",""),"message":"موجودی ارسال نشده"})
            continue
        try:
            pid=p.get('mapped_id'); vid=p.get('variation_id')
            pid, vid, resolved = resolve_sync_target(pid, vid)
            sync_stock_item(w,pid,vid,p['stock']); updated+=1
            synced.append({
                "code": p.get("code"),
                "name": p.get("name", ""),
                "stock": p.get("stock", 0),
                "mapped_id": pid,
                "variation_id": vid,
                "resolved_variation_id": vid,
                "mapped_name": p.get("mapped_name", ""),
            })
        except Exception as e:
            failed.append({"code":p.get("code"),"name":p.get("name",""),"message":str(e)})
    if updated:
        cache_clear("sync-selected")
    return jsonify({"status":"success","updated":updated,"failed":failed,"skipped":skipped,"synced":synced})

@app.route('/api/sync-mapped-products', methods=['POST'])
def sync_mapped_products():
    try:
        products = parse_csv(PRODUCTS_CSV)
        report = sync_mapped_stocks(products)
        return jsonify({"status":"success", "report":report, "synced":len(report['synced']), "failed":len(report['failed']), "unmapped":len(report['unmapped'])})
    except Exception as e:
        return jsonify({"status":"error","message":str(e)}),500

POST_PROVIDERS = {
    "https://tracking.post.ir/": {"company":"post", "title":"شرکت پست"},
    "https://tipaxco.com/tracking": {"company":"tipax", "title":"تیپاکس"},
    "https://tracking.dekapost.ir/": {"company":"none", "title":"دکاپست"},
    "https://mahex.com/tracking": {"company":"none", "title":"ماهکس"},
    "https://chaparnet.com/track/": {"company":"none", "title":"چاپار"},
}

def shipping_company_from_provider(provider):
    p=(provider or '').lower()
    if provider in POST_PROVIDERS:
        return POST_PROVIDERS[provider]["company"]
    if 'tipax' in p:
        return 'tipax'
    if 'dekapost' in p:
        return 'dekapost'
    if 'mahex' in p:
        return 'mahex'
    if 'chapar' in p:
        return 'chapar'
    if 'post.ir' in p or 'tracking.post' in p:
        return 'post'
    return 'post'

def provider_title_from_provider(provider):
    if provider in POST_PROVIDERS:
        return POST_PROVIDERS[provider]["title"]
    return {'post':'شرکت پست','tipax':'تیپاکس','dekapost':'دکاپست','mahex':'ماهکس','chapar':'چاپار','none':'هیچ کدام'}.get(shipping_company_from_provider(provider), 'شرکت پست')

def save_order_tracking_fields(order_id, tracking, provider):
    provider = provider or 'https://tracking.post.ir/'
    company=shipping_company_from_provider(provider)
    provider_title=provider_title_from_provider(provider)
    tracking_url = provider.rstrip('/') + '/' + tracking if provider else tracking
    payload={
        "meta_data":[
            {"key":"tracking_number","value":tracking},
            {"key":"_tracking_number","value":tracking},
            {"key":"shipping_company_name","value":company},
            {"key":"_shipping_company_name","value":company},
            {"key":"shipping_company_title","value":provider_title},
            {"key":"_shipping_company_title","value":provider_title},
            {"key":"tracking_url","value":tracking_url},
            {"key":"_tracking_url","value":tracking_url},
            {"key":"boom_tracking_number","value":tracking},
            {"key":"_boom_tracking_number","value":tracking},
            {"key":"boom_shipping_company_name","value":company},
            {"key":"_boom_shipping_company_name","value":company},
            {"key":"_post_tracking_code","value":tracking},
            {"key":"_post_tracking_provider","value":provider},
            {"key":"_post_tracking_provider_title","value":provider_title},
            {"key":"pwoosms_message","value":tracking},
            {"key":"_pwoosms_message","value":tracking},
            {"key":"select_group","value":provider},
            {"key":"_select_group","value":provider},
            {"key":"_tracking_provider_title","value":provider_title},
            {"key":"_jluxe_tracking_saved_from_app","value":"yes"},
        ]
    }
    resp=wc().put(f"orders/{order_id}",payload)
    js=resp.json()
    if getattr(resp, 'status_code', 200) >= 400 or (isinstance(js, dict) and js.get('code')):
        raise RuntimeError(js.get('message', 'خطا در ذخیره کد رهگیری') if isinstance(js, dict) else str(js))
    note=f"کد رهگیری مرسوله ثبت شد: {tracking}\nارائه‌دهنده خدمات پست: {provider_title}\nلینک پیگیری: {tracking_url}\nثبت‌شده از پنل پروژه X"
    note_resp = None
    try:
        note_resp = wc().post(f"orders/{order_id}/notes", {"note": note, "customer_note": False}).json()
    except Exception as e:
        print(f"tracking note error: {e}")
    return js, company, provider_title, tracking_url, note_resp

def detect_basalam(o):
    if 'basalam' in o.get('payment_method','').lower(): return True
    if 'باسلام' in o.get('payment_method_title',''): return True
    for m in o.get('meta_data',[]):
        if 'basalam' in str(m.get('key','')).lower(): return True
    return False

@app.route('/api/site-orders')
def site_orders():
    # request.args.get(..., type=int) پیش‌فرض را برمی‌گرداند اگر مقدار عدد معتبر نباشد
    # (به‌جای raise کردن)، پس per/pg همیشه قبل از try تعریف شده‌اند و بلوک except
    # هیچ‌وقت با NameError روی per کرش نمی‌کند.
    per=request.args.get('per_page',20,type=int) or 20
    pg=request.args.get('page',1,type=int) or 1
    try:
        resp=wc().get("orders",params={"per_page":per,"page":pg,"order":"desc"})
        orders=resp.json()
        if not isinstance(orders, list):
            msg = orders.get('message', str(orders)) if isinstance(orders, dict) else str(orders)
            return jsonify({"status":"error","message":msg,"orders":[],"page":pg,"per_page":per,
                            "total":0,"total_pages":1}), 502
        def _int_header(name, default):
            try:
                return int(resp.headers.get(name, default))
            except (TypeError, ValueError):
                return default
        total_pages=_int_header('X-WP-TotalPages',1)
        total_count=_int_header('X-WP-Total',0)
        regs=jload(MAHAK_REG,{})
        result=[]
        for o in orders:
            items=[]
            for i in o.get('line_items',[]):
                raw_name = i.get('name','')
                # جدا کردن نام اصلی از واریانت (WooCommerce با " - " جدا می‌کنه)
                if ' - ' in raw_name:
                    parts = raw_name.rsplit(' - ', 1)
                    base_name = parts[0].strip()
                    variant_suffix = parts[1].strip()
                else:
                    base_name = raw_name
                    variant_suffix = ''
                # فیلتر meta_data برای ویژگی‌های واریانت
                raw_meta = i.get('meta_data') or []
                clean_meta = [
                    m for m in raw_meta
                    if not str(m.get('key','')).startswith('_')
                    and m.get('display_key') and m.get('display_value')
                ]
                items.append({
                    "name": base_name,
                    "variant": variant_suffix,
                    "quantity": i.get('quantity'),
                    "total": i.get('total'),
                    "meta_data": clean_meta,
                    "image": (i.get('image') or {}).get('src', '')
                })
            shipping_lines=o.get('shipping_lines',[]) or []
            shipping_methods=[{"id":s.get('id'),"method_id":s.get('method_id'),"method_title":s.get('method_title'),"total":s.get('total')} for s in shipping_lines]
            # نکته مهم: قالب/تم سایت («Boom») توضیحات اختیاری مشتری را در فیلد استاندارد
            # ووکامرس customer_note ذخیره نمی‌کند؛ آن را در متای سفارش با کلید
            # _boom_custom_delivery-date می‌گذارد (برچسبش در سایت «توضیحات (اختیاری)» است،
            # هرچند اسم فنی کلید delivery-date است). اول این را چک می‌کنیم، وگرنه فیلد
            # استاندارد customer_note به‌عنوان fallback.
            customer_note = meta_value(o, '_boom_custom_delivery-date', '') or o.get('customer_note') or o.get('note') or ''
            result.append({"id":o['id'],"status":o['status'],"date_created":o['date_created'].replace('T',' '),
                "total":o['total'],"billing":o.get('billing',{}),"shipping":o.get('shipping',{}),"items":items,
                "shipping_methods":shipping_methods,"shipping_method_title":'، '.join([s.get('method_title') or '' for s in shipping_methods]).strip('، '),
                "customer_note":customer_note,"payment_method_title":o.get('payment_method_title',''),"is_basalam":detect_basalam(o),
                "tracking_number":meta_value(o,'tracking_number') or meta_value(o,'_tracking_number') or meta_value(o,'boom_tracking_number') or meta_value(o,'_post_tracking_code') or meta_value(o,'pwoosms_message'),
                "tracking_provider":meta_value(o,'_post_tracking_provider') or meta_value(o,'select_group') or meta_value(o,'_select_group'),
                "tracking_provider_title":meta_value(o,'_post_tracking_provider_title') or meta_value(o,'_tracking_provider_title'),
                "tracking_url":meta_value(o,'tracking_url') or meta_value(o,'_tracking_url'),
                "shipping_company_name":meta_value(o,'shipping_company_name') or meta_value(o,'_shipping_company_name'),
                "mahak_registered":regs.get(str(o['id']),{}).get('registered',False)})
        return jsonify({"orders":result,"page":pg,"per_page":per,"total":total_count,"total_pages":total_pages})
    except Exception as e:
        print(f"orders: {e}")
        return jsonify({"status":"error","message":str(e),"orders":[],"page":pg,"per_page":per,
                        "total":0,"total_pages":1}), 502

VALID_ORDER_STATUSES = {"pending", "processing", "on-hold", "completed", "cancelled", "refunded", "failed"}

@app.route('/api/update-order-status', methods=['POST'])
def update_order_status():
    d = request.get_json(silent=True) or {}
    order_id = d.get('order_id')
    status = str(d.get('status') or '').strip()
    if not order_id:
        return jsonify({"status": "error", "message": "شناسه سفارش ارسال نشده"}), 400
    if status not in VALID_ORDER_STATUSES:
        return jsonify({"status": "error", "message": f"وضعیت سفارش نامعتبر است: {status}"}), 400
    try:
        resp = wc().put(f"orders/{order_id}", {"status": status})
        js = resp.json()
        if getattr(resp, 'status_code', 200) >= 400 or (isinstance(js, dict) and js.get('code')):
            return jsonify({"status": "error", "message": js.get('message', 'خطا در تغییر وضعیت')}), 400
        return jsonify({"status":"success"})
    except Exception as e:
        return jsonify({"status":"error","message":str(e)}),500

@app.route('/api/send-tracking-sms', methods=['POST'])
@app.route('/api/send-post-tracking-code', methods=['POST'])
@app.route('/api/send-tracking-code', methods=['POST'])
def send_tracking_sms():
    d=request.get_json(silent=True) or {}
    order_id=str(d.get('order_id') or '').strip()
    tracking=str(d.get('tracking') or '').strip()
    provider=str(d.get('provider') or '').strip()
    if not order_id or not tracking:
        return jsonify({"status":"error","message":"شماره سفارش و کد رهگیری الزامی است"}),400
    try:
        save_resp, company, provider_title, tracking_url, note_resp = save_order_tracking_fields(order_id, tracking, provider)
        return jsonify({
            "status":"success",
            "message":"کد رهگیری در متاهای سفارش ووکامرس و یادداشت سفارش ثبت شد. ارسال پیامک افزونه نیازمند admin nonce/cookie خود ووکامرس است.",
            "tracking_saved":True,
            "sms_sent":False,
            "sms_managed_by":"woocommerce_admin_ajax",
            "shipping_company_name":company,
            "provider_title":provider_title,
            "tracking_url":tracking_url,
            "order_note":note_resp,
            "order":save_resp,
        })
    except Exception as e:
        return jsonify({"status":"error","message":str(e),"tracking_saved":False}),500

@app.route('/api/mahak-registration', methods=['POST'])
def mahak_reg():
    d = request.get_json(silent=True) or {}
    oid = str(d.get('order_id') or '').strip()
    if not oid:
        return jsonify({"status": "error", "message": "شناسه سفارش ارسال نشده"}), 400
    regs = jload(MAHAK_REG, {})
    if not isinstance(regs, dict):
        regs = {}
    regs[oid] = {"registered": bool(d.get('registered', True)),
                 "registered_at": time.strftime('%Y-%m-%d %H:%M:%S'),
                 "note": d.get('note', '')}
    jsave(MAHAK_REG, regs)
    return jsonify({"status":"success"})

@app.route('/api/mahak-registrations')
def get_mahak_regs(): return jsonify(jload(MAHAK_REG,{}))

@app.route('/api/local-drafts')
def get_drafts(): return jsonify(jload(DRAFTS_FILE,[]))

@app.route('/api/local-drafts', methods=['POST'])
def add_draft():
    d = request.get_json(silent=True)
    if not isinstance(d, dict) or not str(d.get('name') or '').strip():
        return jsonify({"status": "error", "message": "نام محصول برای پیش‌نویس الزامی است"}), 400
    drafts = jload(DRAFTS_FILE, [])
    if not isinstance(drafts, list):
        drafts = []
    d['draft_id'] = str(int(time.time() * 1000))
    d['created_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    drafts.append(d)
    jsave(DRAFTS_FILE, drafts)
    return jsonify({"status":"success","draft_id":d['draft_id']})

@app.route('/api/local-drafts/<did>', methods=['PUT'])
def update_draft(did):
    patch = request.get_json(silent=True)
    if not isinstance(patch, dict):
        return jsonify({"status": "error", "message": "دادهٔ نامعتبر"}), 400
    drafts = jload(DRAFTS_FILE, [])
    for i, d in enumerate(drafts):
        if str(d.get('draft_id')) == str(did):
            drafts[i].update(patch)
            jsave(DRAFTS_FILE, drafts)
            return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "پیش‌نویس پیدا نشد"}), 404

@app.route('/api/local-drafts/<did>', methods=['DELETE'])
def del_draft(did):
    drafts = jload(DRAFTS_FILE, [])
    jsave(DRAFTS_FILE, [d for d in drafts if str(d.get('draft_id')) != str(did)])
    return jsonify({"status":"success"})

def resolve_category_payload(cats):
    """دسته‌بندی‌های ارسالی فرانت‌اند را به ساختار معتبر ووکامرس تبدیل می‌کند.
    ووکامرس برای ساخت محصول فقط category.id را می‌پذیرد؛ ارسال {name} باعث می‌شود
    محصول بی‌دسته ساخته شود (باگ قبلی: دسته‌های جدید بی‌صدا از دست می‌رفتند)."""
    resolved, missing = [], []
    for c in (cats or []):
        if not isinstance(c, dict):
            continue
        if c.get("id"):
            resolved.append({"id": int(c["id"])})
            continue
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        try:
            found = wc().get("products/categories", params={"search": name, "per_page": 100}).json()
            match = next((x for x in found if str(x.get("name", "")).strip().lower() == name.lower()), None) if isinstance(found, list) else None
            if match:
                resolved.append({"id": match["id"]})
            else:
                created = wc().post("products/categories", {"name": name}).json()
                if isinstance(created, dict) and created.get("id"):
                    resolved.append({"id": created["id"]})
                else:
                    missing.append(name)
        except Exception as e:
            print(f"category resolve '{name}': {e}")
            missing.append(name)
    return resolved, missing

@app.route('/api/publish-draft', methods=['POST'])
def publish_draft():
    data = request.get_json(silent=True) or {}
    did = data.get('draft_id')
    pd = data.get('product_data') or {}
    if not isinstance(pd, dict) or not str(pd.get('name') or '').strip():
        return jsonify({"status": "error", "message": "نام محصول ارسال نشده"}), 400
    variations = data.get('variations') or []
    brand_id = data.get('brand_id') or pd.pop('brand_id', None)
    if brand_id:
        try:
            brand_payload = [{"id": int(brand_id)}]
        except (TypeError, ValueError):
            brand_payload = None
        if brand_payload:
            pd['brands'] = brand_payload
            pd['product_brand'] = brand_payload
    else:
        brand_payload = None
    pd['status'] = 'publish' if data.get('publish_now') else 'draft'

    category_warnings = []
    if isinstance(pd.get('categories'), list):
        resolved_cats, missing_cats = resolve_category_payload(pd['categories'])
        pd['categories'] = resolved_cats
        if missing_cats:
            category_warnings.append("این دسته‌ها ساخته نشدند: " + "، ".join(missing_cats))

    try:
        resp = wc().post("products", pd).json()
        if 'id' in resp:
            pid = resp['id']
            if pd.get('type') == 'simple':
                stk = safe_int(pd.get('stock_quantity'))
                try:
                    wc().put(f"products/{pid}", {"manage_stock":True,"stock_quantity":stk,
                        "stock_status":"instock" if stk>0 else "outofstock","backorders":"no"})
                except Exception as e:
                    print(f"publish stock: {e}")
            if brand_payload:
                for key in ("brands","product_brand"):
                    try: wc().put(f"products/{pid}",{key:brand_payload})
                    except Exception as e: print(f"publish brand: {e}")
            for field in ('meta_data','images'):
                if pd.get(field):
                    try: wc().put(f"products/{pid}",{field:pd[field]})
                    except Exception as e: print(f"publish {field}: {e}")
            created_vars = 0
            variation_errors = []
            if pd.get('type') == 'variable':
                for v in variations:
                    try:
                        v["manage_stock"] = True
                        v["stock_quantity"] = safe_int(v.get("stock_quantity"))
                        v["stock_status"] = "instock" if v["stock_quantity"] > 0 else "outofstock"
                        v["backorders"] = "no"
                        vr_resp = wc().post(f"products/{pid}/variations", v)
                        vr = vr_resp.json()
                        if isinstance(vr, dict) and vr.get('id'):
                            created_vars += 1
                        else:
                            variation_errors.append(vr.get('message', 'خطای نامشخص') if isinstance(vr, dict) else str(vr))
                    except Exception as e:
                        print(f"variation: {e}")
                        variation_errors.append(str(e))
            if did:
                jsave(DRAFTS_FILE, [d for d in jload(DRAFTS_FILE, []) if str(d.get('draft_id')) != str(did)])
            cache_clear("publish-draft")
            msg = "محصول در ووکامرس ساخته شد"
            if variation_errors:
                msg += f" اما {len(variation_errors)} واریانت ساخته نشد"
            if category_warnings:
                msg += " | " + " | ".join(category_warnings)
            return jsonify({"status":"success","id":pid,"wc_status":pd['status'],
                            "variations":created_vars,"variation_errors":variation_errors,
                            "warnings":category_warnings,"message":msg})
        return jsonify({"status":"error","message":resp.get('message','خطا'),"wc_code":resp.get('code','')}),400
    except Exception as e: return jsonify({"status":"error","message":str(e)}),500
@app.route('/api/toggle-special-sale', methods=['POST'])
def toggle_special_sale():
    try:
        data = request.get_json(silent=True) or {}
        pid = data.get('id')
        vid = data.get('variation_id')
        if not pid:
            return jsonify({"status":"error","message":"شناسه محصول ارسال نشده"}),400
        current = data.get('current_status')
        if current is None:
            current = data.get('special_sale', False)
        new_status = not bool(current)
        payload = {"meta_data": [{"key": "_is_special_sale", "value": "yes" if new_status else "no"}]}
        if vid:
            resp = wc().put(f"products/{pid}/variations/{vid}", payload)
        else:
            resp = wc().put(f"products/{pid}", payload)
        try:
            body = resp.json()
        except Exception:
            body = {}
        if 200 <= resp.status_code < 300:
            cache_clear("toggle-special-sale")
            return jsonify({"status":"success","special_sale":new_status,"id":pid,"variation_id":vid,"wc":body})
        return jsonify({"status":"error","message":body.get('message','خطا در آپدیت ووکامرس'),"wc":body}),400
    except Exception as e:
        return jsonify({"status":"error","message":str(e)}),500
# این خط باید بعد از تمام Routeها باشد
@app.route('/api/update-product-stock', methods=['POST'])
def update_product_stock():
    try:
        data = request.get_json(silent=True) or {}
        product_id = data.get('id')
        variation_id = data.get('variation_id')
        stock = data.get('stock')
        if not product_id:
            return jsonify({"status":"error","message":"شناسه محصول ارسال نشده"}),400
        if stock is None or str(stock).strip() == '':
            return jsonify({"status":"error","message":"مقدار موجودی ارسال نشده"}),400
        try:
            stock = int(stock)
        except Exception:
            return jsonify({"status":"error","message":"مقدار موجودی نامعتبر است"}),400
        payload = {
            "manage_stock": True,
            "stock_quantity": stock,
            "stock_status": "instock" if stock > 0 else "outofstock",
            "backorders": "no"
        }
        w = wc()
        if variation_id:
            resp = w.put(f"products/{product_id}/variations/{variation_id}", payload)
        else:
            resp = w.put(f"products/{product_id}", payload)
        try:
            body = resp.json()
        except Exception:
            body = {}
        if 200 <= resp.status_code < 300:
            cache_clear("update-product-stock")
            return jsonify({"status":"ok","id":product_id,"variation_id":variation_id,"stock":stock,"wc":body})
        return jsonify({"status":"error","message":body.get('message','خطا در آپدیت موجودی ووکامرس'),"wc":body}),400
    except Exception as e:
        return jsonify({"status":"error","message":str(e)}),500

@app.route('/api/update-product-price', methods=['POST'])
def update_product_price():
    try:
        data = request.get_json(silent=True) or {}
        product_id = data.get('id')
        variation_id = data.get('variation_id')
        regular_price = data.get('regular_price')
        sale_price = data.get('sale_price')
        if not product_id:
            return jsonify({"status":"error","message":"شناسه محصول ارسال نشده"}),400
        payload = {}
        if regular_price is not None and str(regular_price).strip() != '':
            payload["regular_price"] = str(regular_price)
        if sale_price is not None:
            payload["sale_price"] = str(sale_price)
        if not payload:
            return jsonify({"status":"error","message":"هیچ قیمتی برای آپدیت ارسال نشده"}),400
        w = wc()
        if variation_id:
            resp = w.put(f"products/{product_id}/variations/{variation_id}", payload)
        else:
            resp = w.put(f"products/{product_id}", payload)
        try:
            body = resp.json()
        except Exception:
            body = {}
        if 200 <= resp.status_code < 300:
            cache_clear("update-product-price")
            return jsonify({"status":"ok","id":product_id,"variation_id":variation_id,"wc":body})
        return jsonify({"status":"error","message":body.get('message','خطا در آپدیت قیمت ووکامرس'),"wc":body}),400
    except Exception as e:
        return jsonify({"status":"error","message":str(e)}),500

@app.route('/api/get-all-products', methods=['GET'])
def get_all_products():
    """برگرداندن تمام محصولات از CSV"""
    try:
        products = parse_csv(PRODUCTS_CSV)
        return jsonify({'status': 'success', 'products': products})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/sync-batch', methods=['POST'])
def sync_batch():
    """سینک دسته‌ای محصولات"""
    try:
        data = request.get_json() or {}
        batch_products = data.get('products', [])
        
        if not batch_products:
            return jsonify({'status': 'error', 'message': 'لیست خالی'}), 400
        
        all_products = parse_csv(PRODUCTS_CSV)
        products_dict = {p['code']: p for p in all_products}
        batch_full = []
        for p in batch_products:
            if not isinstance(p, dict):
                continue
            code = safe_int(p.get('code')) if p.get('code') is not None else 0
            if code in products_dict:
                batch_full.append(products_dict[code])
        if not batch_full:
            return jsonify({'status': 'error', 'message': 'هیچ کالای معتبری در لیست نبود'}), 400
        
        report = sync_mapped_stocks(batch_full)
        
        return jsonify({
            'status': 'success',
            'synced': len(report['synced']),
            'failed': len(report['failed']),
            'unmapped': len(report['unmapped']),
            'report': report
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500



if __name__ == '__main__':
    import webbrowser
    try:
        _port = int(cfg("port", default="5000"))
    except (TypeError, ValueError):
        _port = 5000
    _host = cfg("host", default="127.0.0.1")
    _debug = str(cfg("debug", default="0")).lower() in ("1", "true", "yes", "on")
    _open = str(cfg("open_browser", default="1")).lower() not in ("0", "false", "no", "off")
    _panel_url = f"http://127.0.0.1:{_port}"
    if _open and not os.environ.get("WERKZEUG_RUN_MAIN"):
        threading.Thread(target=lambda: (time.sleep(1.4), webbrowser.open(_panel_url)), daemon=True).start()
    print("=" * 50); print("  پنل مدیریت جهیزیه لوکس"); print("  " + _panel_url); print("=" * 50)
    app.run(debug=_debug, port=_port, host=_host, threaded=True)
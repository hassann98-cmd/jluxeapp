#!/usr/bin/env python3
"""
تست دودی پنل جهیزیه لوکس — بدون نیاز به اینترنت و ووکامرس واقعی.

اجرا:
    python tests/smoke_test.py

این اسکریپت یک کپی از app.py را در پوشهٔ موقت می‌گذارد (تا mapping.json و CSV
واقعی دست نخورند)، ووکامرس را با یک شیء جعلی جایگزین می‌کند و رفتارهایی را
بررسی می‌کند که در بازبینی اصلاح شده‌اند.
"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

passed = failed = 0


def check(label, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✅ {label}")
    else:
        failed += 1
        print(f"  ❌ {label} {extra}")


class Resp:
    def __init__(self, data, status=200, headers=None):
        self._d = data
        self.status_code = status
        self.headers = headers or {}

    def json(self):
        return self._d


PRODUCT = {
    "id": 500, "name": "محصول متغیر", "type": "variable", "sku": "V500", "status": "publish",
    "variations": [610, 611], "categories": [{"id": 9}],
    "default_attributes": [{"id": 1, "name": "رنگ", "option": "mocha-nescafe"}],
    "attributes": [{"id": 1, "name": "رنگ",
                    "options": ["موکا (نسکافه‌ای)", "قرمز"], "variation": True}],
}
VARS = [
    {"id": 610, "attributes": [{"id": 1, "name": "رنگ", "option": "موکا (نسکافه‌ای)"}],
     "manage_stock": True, "stock_quantity": 3, "status": "publish"},
    {"id": 611, "attributes": [{"id": 1, "name": "رنگ", "option": "قرمز"}],
     "manage_stock": True, "stock_quantity": 8, "status": "draft"},
]


class FakeWC:
    def __init__(self):
        self.calls = []

    def get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint, params))
        if endpoint == "products/500":
            return Resp(dict(PRODUCT))
        if endpoint == "products/500/variations":
            return Resp(VARS, headers={"X-WP-TotalPages": "1"})
        if endpoint == "products/attributes/1/terms":
            return Resp([{"id": 1, "name": "موکا (نسکافه‌ای)", "slug": "mocha-nescafe"}])
        if endpoint == "products/categories":
            return Resp([])
        return Resp({"message": "not found"}, 404)

    def put(self, endpoint, data):
        self.calls.append(("PUT", endpoint, data))
        return Resp({"id": 999, **data})

    def post(self, endpoint, data):
        self.calls.append(("POST", endpoint, data))
        if endpoint == "products":
            return Resp({"id": 900, "name": data.get("name")})
        if endpoint == "products/categories":
            return Resp({"id": 77, "name": data.get("name")})
        return Resp({"id": 901})


def main():
    tmp = tempfile.mkdtemp(prefix="jluxe-test-")
    shutil.copy(os.path.join(ROOT, "app.py"), tmp)
    sys.path.insert(0, tmp)
    import app as A  # noqa: E402

    fake = FakeWC()
    A.wc = lambda: fake
    client = A.app.test_client()

    print("۱) تشخیص ستون‌های CSV")
    csv_path = os.path.join(tmp, "sample.csv")
    with open(csv_path, "w", encoding="utf-8") as f:
        f.write("کد,بارکد,نام کامل کالا,شاخص کالا,موجودی,قیمت خرید\n"
                "۱۰۱,۶۲۶۰۰۰۱,کالای یک,شاخص یک,۵,۲۵۰۰۰\n"
                "102,6260002,کالای دو,شاخص دو,7,30000\n")
    items, meta = A.parse_csv_meta(csv_path)
    check("۲ ردیف خوانده شد (ارقام فارسی)", len(items) == 2, len(items))
    check("کد ستون بارکد انتخاب نشد", meta["columns"]["code"] == 0, meta["columns"])
    check("موجودی از ستون «موجودی»", items[0]["stock"] == 5, items[0])

    with open(csv_path, "w", encoding="utf-8") as f:
        f.write("foo,bar\n1,2\n")
    try:
        A.parse_csv_meta(csv_path)
        check("CSV بدون ستون لازم رد می‌شود", False)
    except A.CsvFormatError:
        check("CSV بدون ستون لازم رد می‌شود", True)

    print("۲) JSON خراب → مقدار پیش‌فرض + نسخهٔ پشتیبان")
    bad = os.path.join(tmp, "mapping.json")
    with open(bad, "w", encoding="utf-8") as f:
        f.write("{broken")
    check("خواندن فایل خراب کرش نمی‌کند", A.jload(bad, {"d": 1}) == {"d": 1})
    check("نسخهٔ .corrupt ساخته می‌شود",
          any(".corrupt-" in n for n in os.listdir(tmp)))

    print("۳) تطبیق واریانت پیش‌فرض (اسلاگ ↔ نام)")
    check("واریانت پیش‌فرض درست پیدا می‌شود", A.resolve_sync_target(500, None)[:2] == (500, 610),
          A.resolve_sync_target(500, None)[:2])

    print("۴) سینک موجودی کالای متصل")
    A.jsave(A.MAPPING_FILE, {"101": {"product_id": 500, "variation_id": None}})
    report = A.sync_mapped_stocks([{"code": 101, "name": "کالا", "stock": 4}])
    check("یک کالا سینک شد", len(report["synced"]) == 1 and not report["failed"], report)
    puts = [c for c in fake.calls if c[0] == "PUT"]
    check("موجودی روی واریانت ۶۱۰ نشست",
          puts and puts[-1][1] == "products/500/variations/610" and puts[-1][2]["stock_quantity"] == 4,
          puts[-1] if puts else None)
    check("کش پس از سینک پاک شد", A.CACHE == {})

    print("۵) اعتبارسنجی مسیرهای نوشتن")
    for url, body in [
        ("/api/update-site-product", {}),
        ("/api/update-order-status", {}),
        ("/api/mahak-registration", {}),
        ("/api/local-drafts", {}),
        ("/api/publish-draft", {}),
        ("/api/update-product-stock", {}),
        ("/api/sync-batch", {}),
    ]:
        r = client.post(url, json=body)
        check(f"{url} با بدنهٔ خالی ۴۰۰ می‌دهد", r.status_code == 400,
              f"{r.status_code} {r.get_json()}")

    print("۶) ذخیرهٔ محصول: موجودی متنی و خطای واریانت")
    r = client.post("/api/update-site-product", json={
        "id": 500, "name": "محصول متغیر", "status": "publish",
        "variations": [{"id": 610, "stock_quantity": "12", "price": "1000", "status": "publish"}],
    })
    check("موجودی رشته‌ای «12» پذیرفته می‌شود", r.status_code == 200, r.get_json())
    puts = [c for c in fake.calls if c[0] == "PUT"]
    check("مقدار عددی ۱۲ ارسال شد",
          any(p[1] == "products/500/variations/610" and p[2].get("stock_quantity") == 12 for p in puts),
          puts[-3:])

    print("۷) انتشار پیش‌نویس: دستهٔ تازه ساخته می‌شود")
    r = client.post("/api/publish-draft", json={
        "publish_now": True,
        "product_data": {"name": "محصول تست", "type": "variable",
                         "categories": [{"id": 9}, {"name": "دسته تازه"}]},
        "variations": [{"attributes": [{"id": 1, "option": "قرمز"}], "stock_quantity": 2}],
    })
    j = r.get_json() or {}
    check("محصول ساخته شد", r.status_code == 200 and j.get("id") == 900, j)
    check("دستهٔ ناموجود ساخته شد",
          any(c[0] == "POST" and c[1] == "products/categories" and c[2]["name"] == "دسته تازه"
              for c in fake.calls))

    print("۸) گارد میزبان/مبدأ")
    r = client.get("/", headers={"Host": "evil.com"})
    check("میزبان غریبه ۴۰۳", r.status_code == 403, r.status_code)
    r = client.post("/api/save-mapping", json={}, headers={"Origin": "http://evil.com"})
    check("Origin غریبه ۴۰۳", r.status_code == 403, r.status_code)

    print("۹) تنظیمات غیرمحرمانه")
    r = client.get("/api/app-config")
    body = r.get_json() or {}
    check("app-config پاسخ می‌دهد", r.status_code == 200 and "site_base" in body, body)
    check("کلیدهای محرمانه در پاسخ نیست",
          not any(k in body for k in ("wc_key", "wc_secret", "wp_app_password")), body)

    print("۱۰) آپلود CSV نامعتبر نباید فایل فعلی را خراب کند")
    good = os.path.join(tmp, "file1.csv")
    with open(good, "w", encoding="utf-8") as f:
        f.write("کد,نام کامل کالا,موجودی,قیمت خرید\n1,الف,2,3\n")
    before = open(good, "rb").read()
    bad_csv = os.path.join(tmp, "bad.csv")
    with open(bad_csv, "w", encoding="utf-8") as f:
        f.write("x,y\n1,2\n")
    with open(bad_csv, "rb") as fh:
        r = client.post("/api/upload-csv", data={"file": (fh, "bad.csv")},
                        content_type="multipart/form-data")
    check("آپلود نامعتبر ۴۰۰", r.status_code == 400, r.get_json())
    check("فایل قبلی دست‌نخورده ماند", open(good, "rb").read() == before)
    check("فایل موقت باقی نماند",
          not [n for n in os.listdir(tmp) if n.endswith(".upload")], os.listdir(tmp))

    print()
    print(f"نتیجه: {passed} موفق، {failed} ناموفق")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

"""Strictly Read-Only Mahak SQL Server connector with auto-auth & GoodInf schema support."""
from __future__ import annotations

import re
import sys
from typing import Any, Dict, List, Optional, Tuple

import mahak_cred
import storage

try:
    import pyodbc
except ImportError:
    pyodbc = None  # type: ignore

MAHAK_DEFAULT_LOGIN = ("sa", "6070582")

_LOGIN_FAIL_RE = re.compile(r"(?:28000|18456|18470|login failed)", re.IGNORECASE)

FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|EXEC|EXECUTE|MERGE|CREATE|GRANT|REVOKE|DENY|BACKUP|RESTORE|DBCC|SHUTDOWN|SP_|XP_)\b",
    re.IGNORECASE,
)

PREFERRED_DRIVERS = [
    "ODBC Driver 18 for SQL Server",
    "ODBC Driver 17 for SQL Server",
    "ODBC Driver 13 for SQL Server",
    "SQL Server Native Client 11.0",
    "SQL Server",
]


def _normalize_fa(text: str) -> str:
    return (text or "").replace("ي", "ی").replace("ك", "ک").strip()


def is_login_failure(exc: BaseException) -> bool:
    return bool(_LOGIN_FAIL_RE.search(str(exc)))


def is_readonly_select(sql: str) -> Tuple[bool, str]:
    text = (sql or "").strip()
    if not text:
        return False, "کوئری خالی است."
    cleaned = re.sub(r"--[^\n]*", " ", text)
    cleaned = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.DOTALL).strip()
    if not re.match(r"^(SELECT|WITH)\b", cleaned, re.IGNORECASE):
        return False, "فقط کوئری‌های خواندنی (SELECT) مجاز هستند."
    if ";" in cleaned.rstrip(";"):
        return False, "اجرای چند دستور هم‌زمان مجاز نیست."
    m = FORBIDDEN_SQL_RE.search(cleaned)
    if m:
        return False, f"دستور غیرمجاز در کوئری خواندنی شناسایی شد: {m.group(1)}"
    return True, ""


def list_odbc_drivers() -> List[str]:
    if pyodbc is None:
        return []
    try:
        installed = list(pyodbc.drivers())
    except Exception:
        return []
    sql_drivers = [d for d in installed if "sql" in d.lower()]
    ordered = [d for d in PREFERRED_DRIVERS if d in sql_drivers]
    for d in sql_drivers:
        if d not in ordered:
            ordered.append(d)
    return ordered


def pick_driver(configured: str = "") -> str:
    if configured:
        return configured
    drivers = list_odbc_drivers()
    return drivers[0] if drivers else "ODBC Driver 17 for SQL Server"


def discover_sql_instances() -> List[str]:
    candidates: List[str] = []
    if sys.platform.startswith("win"):
        try:
            import winreg  # type: ignore

            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    key = winreg.OpenKey(
                        winreg.HKEY_LOCAL_MACHINE,
                        r"SOFTWARE\Microsoft\Microsoft SQL Server\Instance Names\SQL",
                        0,
                        winreg.KEY_READ | view,
                    )
                    idx = 0
                    while True:
                        try:
                            name, _, _ = winreg.EnumValue(key, idx)
                            inst = "." if name.upper() == "MSSQLSERVER" else f".\\{name}"
                            if inst not in candidates:
                                candidates.append(inst)
                            idx += 1
                        except OSError:
                            break
                    winreg.CloseKey(key)
                except OSError:
                    continue
        except Exception:
            pass

    for default_inst in [r"localhost\MAHAK", r".\MAHAK", r"localhost\SQLEXPRESS", r".\SQLEXPRESS", "localhost"]:
        if default_inst not in candidates:
            candidates.append(default_inst)
    return candidates


def build_conn_str(
    mahak_cfg: Dict[str, Any],
    database_override: Optional[str] = None,
    sql_login_override: Optional[Tuple[str, str]] = None,
    server_override: Optional[str] = None,
) -> str:
    driver = pick_driver(mahak_cfg.get("driver") or "")
    server = (server_override if server_override is not None else (mahak_cfg.get("server") or r"localhost\MAHAK")).strip()
    database = (database_override if database_override is not None else (mahak_cfg.get("database") or "")).strip() or "master"
    auth_type = (mahak_cfg.get("auth_type") or "auto").strip().lower()

    parts = [
        f"DRIVER={{{driver}}}",
        f"SERVER={server}",
        f"DATABASE={database}",
        "ApplicationIntent=ReadOnly",
        "TrustServerCertificate=yes",
    ]
    if "18" in driver:
        parts.append("Encrypt=Optional")

    if sql_login_override is not None:
        user, pwd = sql_login_override
        parts.append(f"UID={user}")
        parts.append(f"PWD={pwd}")
    elif auth_type == "sql" or (auth_type == "auto" and mahak_cfg.get("username") and mahak_cfg.get("password")):
        user = (mahak_cfg.get("username") or "").strip()
        pwd = mahak_cfg.get("password") or ""
        parts.append(f"UID={user}")
        parts.append(f"PWD={pwd}")
    else:
        parts.append("Trusted_Connection=yes")
    return ";".join(parts) + ";"


def _open_pyodbc(conn_str: str, timeout: int = 8):
    if pyodbc is None:
        raise RuntimeError("کتابخانه pyodbc نصب نیست. لطفاً دستور pip install pyodbc را اجرا کنید.")
    return pyodbc.connect(conn_str, timeout=timeout, autocommit=True)


def connect_readonly(
    mahak_cfg: Dict[str, Any],
    database_override: Optional[str] = None,
    timeout: int = 8,
    allow_auto_fallback: bool = True,
    allow_memory_scan: bool = True,
):
    """Connect strictly read-only to Mahak SQL Server with automatic fallback:
    1. Configured auth (saved SQL login or Windows Authentication)
    2. Mahak default SQL login (sa / 6070582) on 18456/28000 login failure
    3. Running Mahak process memory scan (MahakApp.exe / Mahak.exe) + save discovered credentials
    """
    auth_type = (mahak_cfg.get("auth_type") or "auto").strip().lower()
    explicit_sql = auth_type == "sql" and bool((mahak_cfg.get("username") or "").strip()) and bool(mahak_cfg.get("password") or "")

    # Attempt 1: configured mode
    try:
        return _open_pyodbc(build_conn_str(mahak_cfg, database_override=database_override), timeout=timeout)
    except Exception as first_err:
        if not (allow_auto_fallback and is_login_failure(first_err) and not explicit_sql):
            raise

        # Attempt 2: Mahak vendor default sa / 6070582
        try:
            conn = _open_pyodbc(
                build_conn_str(
                    mahak_cfg,
                    database_override=database_override,
                    sql_login_override=MAHAK_DEFAULT_LOGIN,
                ),
                timeout=timeout,
            )
            storage.save_config(
                {
                    "mahak": {
                        "auth_type": "sql",
                        "username": MAHAK_DEFAULT_LOGIN[0],
                        "password": MAHAK_DEFAULT_LOGIN[1],
                    }
                }
            )
            storage.add_log("mahak_auth", "اتصال خودکار با نام کاربری پیش‌فرض محک (sa) برقرار و ذخیره شد.", level="success")
            return conn
        except Exception as second_err:
            if not (allow_memory_scan and is_login_failure(second_err)):
                raise

        # Attempt 3: Read connection string from running Mahak process memory
        creds, status_msg = mahak_cred.scan_for_credentials(storage.SCAN_RESULT_PATH, allow_elevation=True)
        if not creds or not creds.get("password"):
            raise RuntimeError(
                f"ورود ویندوزی و رمز پیش‌فرض محک هر دو رد شدند. تلاش برای خواندن اتصال از محک باز: {status_msg}"
            ) from first_err

        discovered_server = creds.get("data_source") or mahak_cfg.get("server") or r"localhost\MAHAK"
        discovered_db = database_override if database_override is not None else (mahak_cfg.get("database") or creds.get("database") or "master")
        conn = _open_pyodbc(
            build_conn_str(
                mahak_cfg,
                database_override=discovered_db,
                sql_login_override=(creds["user"], creds["password"]),
                server_override=discovered_server,
            ),
            timeout=timeout,
        )
        save_patch: Dict[str, Any] = {
            "auth_type": "sql",
            "username": creds["user"],
            "password": creds["password"],
            "server": discovered_server,
        }
        if creds.get("database") and not mahak_cfg.get("database"):
            save_patch["database"] = creds["database"]
        storage.save_config({"mahak": save_patch})
        storage.add_log(
            "mahak_auth",
            f"مشخصات اتصال از برنامهٔ در حال اجرای محک خوانده و ذخیره شد (سرور: {discovered_server}، دیتابیس: {creds.get('database') or '—'}).",
            level="success",
        )
        return conn


def auto_detect_from_running_mahak(mahak_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """One-click wizard: scan running Mahak (or test default sa/6070582), discover DB, schema, currency & price levels."""
    used_method = ""
    server = (mahak_cfg.get("server") or "").strip()
    database = (mahak_cfg.get("database") or "").strip()
    user = ""
    password = ""

    # 1. Prefer scanning running Mahak process first (gives exact server + active database + real password!)
    creds, scan_msg = mahak_cred.scan_for_credentials(storage.SCAN_RESULT_PATH, allow_elevation=True)
    if creds and creds.get("password"):
        user = creds["user"]
        password = creds["password"]
        if creds.get("data_source"):
            server = creds["data_source"]
        if creds.get("database"):
            database = creds["database"]
        used_method = "خوانده‌شده از برنامهٔ در حال اجرای محک"
    else:
        # 2. Fallback: try discovered SQL instances with Windows Auth or default sa/6070582
        instances = ([server] if server else []) + [i for i in discover_sql_instances() if i != server]
        found_conn = None
        for inst in instances:
            for login in (None, MAHAK_DEFAULT_LOGIN):
                try:
                    c = _open_pyodbc(
                        build_conn_str(mahak_cfg, database_override="master", sql_login_override=login, server_override=inst),
                        timeout=4,
                    )
                    found_conn = c
                    server = inst
                    if login:
                        user, password = login
                        used_method = "ورود با رمز پیش‌فرض کارخانه‌ای محک (sa)"
                    else:
                        used_method = "ورود ویندوزی (Windows Authentication)"
                    break
                except Exception:
                    continue
            if found_conn is not None:
                break
        if found_conn is None:
            raise RuntimeError(
                f"اتصال خودکار انجام نشد. پیام بررسی محک: {scan_msg}"
            )
        found_conn.close()

    # Build working config
    working_cfg = dict(mahak_cfg)
    working_cfg["server"] = server or r"localhost\MAHAK"
    if user and password:
        working_cfg["auth_type"] = "sql"
        working_cfg["username"] = user
        working_cfg["password"] = password
    else:
        working_cfg["auth_type"] = "windows"

    # Discover databases and pick best Mahak catalog if database wasn't found
    dbs = list_databases(working_cfg, allow_auto_fallback=False)
    if not database or database not in dbs:
        database = _pick_best_mahak_db(working_cfg, dbs)
    working_cfg["database"] = database

    # Inspect schema, currency & price levels on selected database
    with connect_readonly(working_cfg, allow_auto_fallback=False, allow_memory_scan=False) as conn:
        meta = detect_mahak_schema(
            conn,
            price_level=working_cfg.get("price_level") or "default",
            price_column=working_cfg.get("price_column") or "",
            store_code=working_cfg.get("store_code") or "",
        )
        currency = read_mahak_currency(conn)
        levels = read_sale_level_names(conn)

    # Save detected settings immediately
    save_payload: Dict[str, Any] = {
        "mahak": {
            "server": working_cfg["server"],
            "database": working_cfg["database"],
            "auth_type": working_cfg["auth_type"],
            "username": working_cfg.get("username", ""),
            "password": working_cfg.get("password", ""),
            "detected_currency": currency or "",
            "detected_schema": meta.get("schema_name", ""),
        }
    }
    if currency == "toman":
        save_payload["sync"] = {"divide_by_10": False}
    elif currency == "rial":
        save_payload["sync"] = {"divide_by_10": True}
    storage.save_config(save_payload)

    storage.add_log(
        "mahak_autodetect",
        f"اتصال محک خودکار تنظیم شد ({used_method}) — سرور: {working_cfg['server']} | دیتابیس: {working_cfg['database']} | واحد پول: {currency or 'نامشخص'}",
        level="success",
    )
    return {
        "method": used_method,
        "server": working_cfg["server"],
        "database": working_cfg["database"],
        "databases": dbs,
        "auth_type": working_cfg["auth_type"],
        "username": working_cfg.get("username", ""),
        "currency": currency,
        "price_levels": levels,
        "meta": meta,
    }


def list_databases(mahak_cfg: Dict[str, Any], allow_auto_fallback: bool = True) -> List[str]:
    with connect_readonly(mahak_cfg, database_override="master", allow_auto_fallback=allow_auto_fallback) as conn:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sys.databases WHERE database_id > 4 AND state = 0 ORDER BY name ASC")
        names = [str(row[0]) for row in cur.fetchall()]
    names.sort(key=lambda n: (0 if n.lower() == "mahak" else (1 if "mahak" in n.lower() and "test" not in n.lower() else 2), n.lower()))
    return names


def _pick_best_mahak_db(mahak_cfg: Dict[str, Any], dbs: List[str]) -> str:
    """Pick the real active Mahak DB by checking dbo.GoodInf or dbo.Products."""
    non_test = [d for d in dbs if not re.search(r"test|demo|sample", d, re.IGNORECASE)]
    ordered = non_test + [d for d in dbs if d not in non_test]
    for db_name in ordered:
        try:
            with connect_readonly(mahak_cfg, database_override=db_name, allow_auto_fallback=False, allow_memory_scan=False) as conn:
                tables = inspect_tables(conn)
                if "goodinf" in tables or ("products" in tables and "productdetails" in tables):
                    return db_name
        except Exception:
            continue
    return ordered[0] if ordered else ""


def inspect_tables(conn) -> Dict[str, List[str]]:
    cur = conn.cursor()
    cur.execute(
        """
        SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME
        FROM INFORMATION_SCHEMA.COLUMNS
        ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION
        """
    )
    tables: Dict[str, List[str]] = {}
    for _schema, table, col in cur.fetchall():
        key = str(table).lower()
        tables.setdefault(key, []).append(str(col))
    return tables


def _find_col(cols: List[str], candidates: List[str]) -> Optional[str]:
    lower_map = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand and cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def read_mahak_currency(conn) -> str:
    """Read Mahak base currency from dbo.AccCurrency (CurBase = 1). Returns 'toman', 'rial', or ''."""
    try:
        cur = conn.cursor()
        cur.execute("SELECT CurTitle FROM dbo.[AccCurrency] WHERE CurBase = 1")
        row = cur.fetchone()
        if not row or not row[0]:
            return ""
        title = _normalize_fa(str(row[0]))
        if "تومان" in title:
            return "toman"
        if "ریال" in title:
            return "rial"
    except Exception:
        pass
    return ""


def read_sale_level_names(conn) -> List[Dict[str, str]]:
    """Read Mahak sale price level names from dbo.CostLevel WHERE CostType = 1."""
    levels: Dict[int, str] = {}
    try:
        cur = conn.cursor()
        cur.execute("SELECT Code, Name FROM dbo.[CostLevel] WHERE CostType = 1 ORDER BY Code ASC")
        for row in cur.fetchall():
            try:
                code = int(row[0])
            except (TypeError, ValueError):
                continue
            if 1 <= code <= 10:
                name = _normalize_fa(str(row[1] or "")) or f"سطح قیمتی {code}"
                levels[code] = name
    except Exception:
        pass
    out = [{"key": "default", "label": "سطح قیمتی پیش‌فرض هر کالا در محک (پیشنهادی)"}]
    for i in range(1, 11):
        out.append({"key": str(i), "label": f"سطح {i}: {levels.get(i, f'سطح قیمتی {i}')}"})
    return out


def _barcode_rank(code: str) -> Tuple[int, int, str]:
    """Prefer real GS1/product barcodes over 20-29 store-scale codes."""
    c = (code or "").strip()
    if not c:
        return (9, 999, "")
    is_scale = 1 if (len(c) >= 12 and c[:2].isdigit() and 20 <= int(c[:2]) <= 29) else 0
    return (is_scale, len(c), c)


def detect_mahak_schema(
    conn,
    price_level: str = "default",
    price_column: str = "",
    store_code: str = "",
) -> Dict[str, Any]:
    """Detect Mahak schema:
    1) Standard Mahak Desktop (dbo.GoodInf + GoodCostDiscount + GoodGrps + Items + Kardex)
    2) Mahak Web/Modern (Products + ProductDetails + ProductDetailStoreAssets)
    3) Classic fallback (Goods / Kala)
    """
    tables = inspect_tables(conn)

    # Pattern 1: Real Mahak Desktop (dbo.GoodInf)
    if "goodinf" in tables:
        g_cols = tables["goodinf"]
        c_code = _find_col(g_cols, ["Code"])
        c_name = _find_col(g_cols, ["Name"])
        c_grp = _find_col(g_cols, ["GrpCode"])
        c_stock = _find_col(g_cols, ["Mogodi", "Stock", "Mojodi"])
        c_consumer = _find_col(g_cols, ["ConsumerPrice"])
        if c_code and c_name:
            has_levels = "goodcostdiscount" in tables
            has_groups = "goodgrps" in tables
            has_items = "items" in tables
            has_kardex = "kardex" in tables
            return {
                "detected": True,
                "schema_type": "mahak_goodinf",
                "schema_name": "محک دسکتاپ استاندارد (GoodInf + GoodCostDiscount)",
                "has_levels": has_levels,
                "has_groups": has_groups,
                "has_items": has_items,
                "has_kardex": has_kardex,
                "stock_col": c_stock or "",
                "consumer_col": c_consumer or "",
                "grp_col": c_grp or "",
                "sql": "",
                "price_columns": [f"CostLevel_Sell_{i}" for i in range(1, 11)] if has_levels else [],
            }

    # Pattern 2: Mahak Modern (Products + ProductDetails)
    if "products" in tables and "productdetails" in tables:
        p_cols = tables["products"]
        pd_cols = tables["productdetails"]
        p_id = _find_col(p_cols, ["ProductId", "Id"])
        p_code = _find_col(p_cols, ["ProductCode", "Code"])
        p_name = _find_col(p_cols, ["Name", "ProductName", "Title"])
        p_del = _find_col(p_cols, ["Deleted", "IsDeleted"])
        p_cat = _find_col(p_cols, ["ProductCategoryId", "CategoryId"])
        pd_id = _find_col(pd_cols, ["ProductDetailId", "Id"])
        pd_pid = _find_col(pd_cols, ["ProductId"])
        pd_barcode = _find_col(pd_cols, ["Barcode", "BarCode"])
        pd_price = _find_col(pd_cols, [price_column] if price_column else []) or _find_col(
            pd_cols, ["Price1", "Price", "SalePrice", "Price2"]
        )
        pd_del = _find_col(pd_cols, ["Deleted", "IsDeleted"])

        if p_id and p_name and pd_id and pd_pid and pd_price:
            stock_join = ""
            stock_expr = "0"
            if "productdetailstoreassets" in tables:
                sa_cols = tables["productdetailstoreassets"]
                sa_pdid = _find_col(sa_cols, ["ProductDetailId"])
                sa_cnt = _find_col(sa_cols, ["Count1", "Count", "Asset", "Quantity"])
                sa_store = _find_col(sa_cols, ["StoreCode", "StoreId"])
                if sa_pdid and sa_cnt:
                    store_filter = ""
                    if store_code and sa_store and re.match(r"^\d+$", str(store_code).strip()):
                        store_filter = f" WHERE [{sa_store}] = {int(str(store_code).strip())}"
                    stock_join = (
                        f"LEFT JOIN (SELECT [{sa_pdid}] AS pd_id, SUM(ISNULL([{sa_cnt}], 0)) AS total_stock "
                        f"FROM [ProductDetailStoreAssets]{store_filter} GROUP BY [{sa_pdid}]) sa ON sa.pd_id = pd.[{pd_id}]"
                    )
                    stock_expr = "ISNULL(sa.total_stock, 0)"

            cat_join = ""
            cat_expr = "N''"
            if p_cat and "productcategories" in tables:
                c_cols = tables["productcategories"]
                c_id = _find_col(c_cols, ["ProductCategoryId", "CategoryId", "Id"])
                c_name = _find_col(c_cols, ["Name", "CategoryName", "Title"])
                if c_id and c_name:
                    cat_join = f"LEFT JOIN [ProductCategories] cat ON cat.[{c_id}] = p.[{p_cat}]"
                    cat_expr = f"ISNULL(cat.[{c_name}], N'')"

            code_expr = f"CAST(p.[{p_code}] AS NVARCHAR(100))" if p_code else f"CAST(p.[{p_id}] AS NVARCHAR(100))"
            barcode_expr = f"ISNULL(CAST(pd.[{pd_barcode}] AS NVARCHAR(100)), N'')" if pd_barcode else "N''"
            where_parts = []
            if p_del:
                where_parts.append(f"ISNULL(p.[{p_del}], 0) = 0")
            if pd_del:
                where_parts.append(f"ISNULL(pd.[{pd_del}], 0) = 0")
            where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

            sql = f"""
SELECT
    {code_expr} AS mahak_code,
    {barcode_expr} AS barcode,
    ISNULL(p.[{p_name}], N'') AS name,
    {cat_expr} AS category,
    ISNULL(CAST(pd.[{pd_price}] AS FLOAT), 0) AS price,
    CAST({stock_expr} AS FLOAT) AS stock
FROM [Products] p
INNER JOIN [ProductDetails] pd ON pd.[{pd_pid}] = p.[{p_id}]
{stock_join}
{cat_join}
{where_sql}
""".strip()
            return {
                "detected": True,
                "schema_type": "sql",
                "schema_name": "محک نسخه جدید (Products + ProductDetails)",
                "sql": sql,
                "price_columns": [c for c in pd_cols if "price" in c.lower()],
            }

    # Pattern 3: Classic fallback (Goods / Kala)
    for prod_tbl in ("goods", "kala", "tblgoods", "products"):
        if prod_tbl not in tables:
            continue
        cols = tables[prod_tbl]
        c_code = _find_col(cols, ["GoodCode", "ProductCode", "KalaCode", "Code", "GoodID", "ProductId", "Id"])
        c_name = _find_col(cols, ["GoodName", "ProductName", "KalaName", "Name", "Title"])
        c_barcode = _find_col(cols, ["BarCode", "Barcode", "GoodBarcode", "Serial"])
        c_price = _find_col(cols, [price_column] if price_column else []) or _find_col(
            cols, ["Price1", "SellPrice1", "SellPrice", "SalePrice", "Price", "ForoshPrice", "Price2"]
        )
        c_stock = _find_col(cols, ["Mogodi", "Mojodi", "Stock", "Count1", "Count", "Quantity", "Remain"])
        c_del = _find_col(cols, ["Deleted", "IsDeleted", "InActive"])
        if not (c_code and c_name):
            continue
        price_expr = f"ISNULL(CAST(g.[{c_price}] AS FLOAT), 0)" if c_price else "0"
        stock_expr = f"ISNULL(CAST(g.[{c_stock}] AS FLOAT), 0)" if c_stock else "0"
        barcode_expr = f"ISNULL(CAST(g.[{c_barcode}] AS NVARCHAR(100)), N'')" if c_barcode else "N''"
        where_sql = f" WHERE ISNULL(g.[{c_del}], 0) = 0" if c_del else ""
        sql = f"""
SELECT
    CAST(g.[{c_code}] AS NVARCHAR(100)) AS mahak_code,
    {barcode_expr} AS barcode,
    ISNULL(g.[{c_name}], N'') AS name,
    N'' AS category,
    {price_expr} AS price,
    {stock_expr} AS stock
FROM [{prod_tbl}] g
{where_sql}
""".strip()
        return {
            "detected": True,
            "schema_type": "sql",
            "schema_name": f"محک کلاسیک ({prod_tbl})",
            "sql": sql,
            "price_columns": [c for c in cols if "price" in c.lower()],
        }

    interesting = [
        t for t in sorted(tables.keys())
        if any(k in t for k in ("good", "prod", "kala", "store", "cost", "price", "item"))
    ][:30]
    return {
        "detected": False,
        "schema_type": "unknown",
        "schema_name": "شناسایی خودکار انجام نشد — کوئری سفارشی وارد کنید",
        "sql": "",
        "sample_tables": interesting or sorted(tables.keys())[:30],
        "price_columns": [],
    }


def _fetch_goodinf_catalog(conn, meta: Dict[str, Any], price_level: str = "default", store_code: str = "") -> List[Dict[str, Any]]:
    """Read products from real Mahak Desktop schema (GoodInf + GoodCostDiscount + GoodGrps + Items + Kardex)."""
    cur = conn.cursor()
    tables = inspect_tables(conn)

    # 1. Read groups (GoodGrps)
    groups: Dict[str, str] = {}
    if meta.get("has_groups"):
        try:
            gcols = tables.get("goodgrps", [])
            gc = _find_col(gcols, ["Code", "GrpCode"])
            gn = _find_col(gcols, ["Name", "GrpName"])
            if gc and gn:
                cur.execute(f"SELECT [{gc}], [{gn}] FROM dbo.[GoodGrps] WITH (NOLOCK)")
                for r in cur.fetchall():
                    if r[0] is not None:
                        groups[str(r[0]).strip()] = _normalize_fa(str(r[1] or ""))
        except Exception:
            pass

    # 2. Read barcodes (Items: ItemCode -> best of IranCode / BarCode)
    barcodes: Dict[str, str] = {}
    if meta.get("has_items"):
        try:
            icols = tables.get("items", [])
            ic = _find_col(icols, ["ItemCode"])
            ib = _find_col(icols, ["BarCode", "Barcode"])
            ii = _find_col(icols, ["IranCode"])
            if ic and (ib or ii):
                sel = [f"[{ic}]"]
                sel.append(f"[{ib}]" if ib else "NULL")
                sel.append(f"[{ii}]" if ii else "NULL")
                cur.execute(f"SELECT {', '.join(sel)} FROM dbo.[Items] WITH (NOLOCK)")
                for r in cur.fetchall():
                    code = str(r[0] or "").strip()
                    if not code:
                        continue
                    cands = [str(r[2] or "").strip(), str(r[1] or "").strip()]
                    cands = [c for c in cands if c]
                    if not cands:
                        continue
                    best = min(cands, key=_barcode_rank)
                    if code not in barcodes or _barcode_rank(best) < _barcode_rank(barcodes[code]):
                        barcodes[code] = best
        except Exception:
            pass

    # 3. Read sale price levels (GoodCostDiscount)
    level_rows: Dict[str, Dict[str, Any]] = {}
    if meta.get("has_levels"):
        try:
            lcols = tables.get("goodcostdiscount", [])
            l_code = _find_col(lcols, ["GoodCode"])
            l_def = _find_col(lcols, ["Default_CostLevel_Sell_Number"])
            sell_cols = []
            for i in range(1, 11):
                sc = _find_col(lcols, [f"CostLevel_Sell_{i}"])
                if sc:
                    sell_cols.append((i, sc))
            if l_code and sell_cols:
                select_parts = [f"[{l_code}]", f"[{l_def}]" if l_def else "1"] + [f"[{sc}]" for _, sc in sell_cols]
                cur.execute(f"SELECT {', '.join(select_parts)} FROM dbo.[GoodCostDiscount] WITH (NOLOCK)")
                for r in cur.fetchall():
                    gcode = str(r[0] or "").strip()
                    if not gcode:
                        continue
                    try:
                        def_lvl = int(r[1] or 0)
                    except (TypeError, ValueError):
                        def_lvl = 0
                    lvl_map: Dict[int, float] = {}
                    for idx_col, (lvl_num, _) in enumerate(sell_cols, start=2):
                        try:
                            val = float(r[idx_col] or 0)
                        except (TypeError, ValueError):
                            val = 0.0
                        if val > 0:
                            lvl_map[lvl_num] = val
                    level_rows[gcode] = {"default_level": def_lvl, "prices": lvl_map}
        except Exception:
            pass

    # 4. Optional store-specific stock from Kardex
    kardex_stock: Optional[Dict[str, float]] = None
    if store_code and meta.get("has_kardex") and re.match(r"^\d+$", str(store_code).strip()):
        try:
            kcols = tables.get("kardex", [])
            k_kala = _find_col(kcols, ["Kala"])
            k_anbar = _find_col(kcols, ["Anbar"])
            k_tedad = _find_col(kcols, ["Tedad"])
            if k_kala and k_anbar and k_tedad:
                kardex_stock = {}
                cur.execute(
                    f"SELECT [{k_kala}], SUM(ISNULL([{k_tedad}], 0)) FROM dbo.[Kardex] WITH (NOLOCK) WHERE [{k_anbar}] = ? GROUP BY [{k_kala}]",
                    (int(str(store_code).strip()),),
                )
                for r in cur.fetchall():
                    if r[0] is not None:
                        kardex_stock[str(r[0]).strip()] = float(r[1] or 0)
        except Exception:
            kardex_stock = None

    # 5. Read GoodInf rows
    stock_col = meta.get("stock_col") or ""
    grp_col = meta.get("grp_col") or ""
    consumer_col = meta.get("consumer_col") or ""
    sel_cols = [
        "[Code]",
        "[Name]",
        f"[{grp_col}]" if grp_col else "NULL",
        f"ISNULL(CAST([{stock_col}] AS FLOAT), 0)" if stock_col else "0",
        f"ISNULL(CAST([{consumer_col}] AS FLOAT), 0)" if consumer_col else "0",
    ]
    cur.execute(f"SELECT {', '.join(sel_cols)} FROM dbo.[GoodInf] WITH (NOLOCK)")

    forced_level: Optional[int] = None
    if price_level and price_level != "default" and str(price_level).isdigit():
        forced_level = int(price_level)

    results: List[Dict[str, Any]] = []
    for r in cur.fetchall():
        code = str(r[0] or "").strip()
        if not code:
            continue
        name = _normalize_fa(str(r[1] or ""))
        grp_code = str(r[2] or "").strip() if r[2] is not None else ""
        category = groups.get(grp_code, "")
        stock = kardex_stock.get(code, 0.0) if kardex_stock is not None else float(r[3] or 0.0)
        consumer_price = float(r[4] or 0.0)

        price = 0.0
        linfo = level_rows.get(code)
        if linfo:
            pmap = linfo["prices"]
            if forced_level is not None:
                price = float(pmap.get(forced_level, 0.0))
            else:
                dl = linfo["default_level"]
                if 1 <= dl <= 10 and dl in pmap:
                    price = float(pmap[dl])
                elif 1 in pmap:
                    price = float(pmap[1])
                elif pmap:
                    price = float(next(iter(pmap.values())))
        if price <= 0 and consumer_price > 0:
            price = consumer_price

        results.append(
            {
                "mahak_code": code,
                "barcode": barcodes.get(code, ""),
                "name": name,
                "category": category,
                "price": price,
                "stock": stock,
            }
        )
    return results


def fetch_mahak_products(mahak_cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Fetch all products from Mahak SQL Server strictly read-only."""
    with connect_readonly(mahak_cfg) as conn:
        custom_sql = (mahak_cfg.get("custom_sql") or "").strip()
        if custom_sql:
            ok, err = is_readonly_select(custom_sql)
            if not ok:
                raise ValueError(err)
            meta = {"detected": True, "schema_type": "custom", "schema_name": "کوئری سفارشی خواندنی", "sql": custom_sql}
        else:
            meta = detect_mahak_schema(
                conn,
                price_level=(mahak_cfg.get("price_level") or "default").strip(),
                price_column=(mahak_cfg.get("price_column") or "").strip(),
                store_code=(mahak_cfg.get("store_code") or "").strip(),
            )
            if not meta.get("detected"):
                raise RuntimeError(
                    "ساختار جدول کالاهای این نسخهٔ محک خودکار شناسایی نشد. "
                    f"جداول یافت‌شده: {', '.join(meta.get('sample_tables', [])[:12])}"
                )

        currency = read_mahak_currency(conn)
        meta["currency"] = currency

        if meta.get("schema_type") == "mahak_goodinf":
            items = _fetch_goodinf_catalog(
                conn,
                meta,
                price_level=(mahak_cfg.get("price_level") or "default").strip(),
                store_code=(mahak_cfg.get("store_code") or "").strip(),
            )
            return items, meta

        cur = conn.cursor()
        cur.execute(meta["sql"])
        col_names = [d[0].lower() for d in cur.description]
        results: List[Dict[str, Any]] = []
        seen: Dict[str, Dict[str, Any]] = {}
        for row in cur.fetchall():
            rec = dict(zip(col_names, row))
            code = str(rec.get("mahak_code") or rec.get("code") or "").strip()
            if not code:
                continue
            item = {
                "mahak_code": code,
                "barcode": str(rec.get("barcode") or "").strip(),
                "name": _normalize_fa(str(rec.get("name") or "")),
                "category": _normalize_fa(str(rec.get("category") or "")),
                "price": float(rec.get("price") or 0),
                "stock": float(rec.get("stock") or 0),
            }
            if code in seen:
                seen[code]["stock"] += item["stock"]
                if item["price"] > seen[code]["price"]:
                    seen[code]["price"] = item["price"]
                if not seen[code]["barcode"] and item["barcode"]:
                    seen[code]["barcode"] = item["barcode"]
            else:
                seen[code] = item
                results.append(item)
        return results, meta

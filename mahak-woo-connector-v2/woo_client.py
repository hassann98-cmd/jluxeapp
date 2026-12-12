"""WooCommerce REST API v3 client for selective product publish & batch sync."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
import requests


class WooError(RuntimeError):
    pass


class WooClient:
    def __init__(self, woo_cfg: Dict[str, Any]) -> None:
        self.site_url = (woo_cfg.get("site_url") or "").strip().rstrip("/")
        self.ck = (woo_cfg.get("consumer_key") or "").strip()
        self.cs = (woo_cfg.get("consumer_secret") or "").strip()
        self.timeout = int(woo_cfg.get("timeout") or 30)
        self.verify_ssl = bool(woo_cfg.get("verify_ssl", True))
        if not self.site_url or not self.ck or not self.cs:
            raise WooError("آدرس سایت، Consumer Key و Consumer Secret ووکامرس را در تنظیمات وارد کنید.")
        if not self.site_url.startswith(("http://", "https://")):
            self.site_url = "https://" + self.site_url

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "MahakWooConnector/1.0 (WooCommerce-REST)",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

    def _url(self, endpoint: str) -> str:
        return f"{self.site_url}/wp-json/wc/v3/{endpoint.lstrip('/')}"

    def _request(self, method: str, endpoint: str, params: Optional[Dict[str, Any]] = None, payload: Any = None) -> Tuple[Any, Dict[str, str]]:
        q = dict(params or {})
        auth = None
        if self.site_url.startswith("https://"):
            auth = (self.ck, self.cs)
        else:
            q["consumer_key"] = self.ck
            q["consumer_secret"] = self.cs

        try:
            resp = self.session.request(
                method=method,
                url=self._url(endpoint),
                params=q,
                json=payload,
                auth=auth,
                timeout=self.timeout,
                verify=self.verify_ssl,
            )
        except requests.RequestException as exc:
            raise WooError(f"خطای ارتباط با سایت: {exc}") from exc

        # Fallback to query params if host strips HTTP Basic Auth header (common on LiteSpeed/cPanel)
        if resp.status_code == 401 and auth is not None:
            q["consumer_key"] = self.ck
            q["consumer_secret"] = self.cs
            try:
                resp = self.session.request(
                    method=method,
                    url=self._url(endpoint),
                    params=q,
                    json=payload,
                    timeout=self.timeout,
                    verify=self.verify_ssl,
                )
            except requests.RequestException as exc:
                raise WooError(f"خطای ارتباط با سایت: {exc}") from exc

        if resp.status_code >= 400:
            msg = resp.text[:300]
            try:
                j = resp.json()
                if isinstance(j, dict) and j.get("message"):
                    msg = f"{j.get('code', resp.status_code)}: {j['message']}"
            except Exception:
                pass
            raise WooError(f"خطای ووکامرس ({resp.status_code}): {msg}")

        try:
            data = resp.json()
        except Exception as exc:
            raise WooError(f"پاسخ نامعتبر از سایت (JSON نیست): {resp.text[:160]}") from exc
        return data, dict(resp.headers)

    def test_connection(self) -> Dict[str, Any]:
        data, headers = self._request("GET", "products", params={"per_page": 1})
        total = headers.get("X-WP-Total") or headers.get("x-wp-total") or str(len(data) if isinstance(data, list) else 0)
        return {"ok": True, "total_products": int(total) if str(total).isdigit() else 0}

    def fetch_all_sku_map(self) -> Dict[str, Dict[str, Any]]:
        """Read all existing WooCommerce products & variations (read-only) to build SKU -> ID map."""
        sku_map: Dict[str, Dict[str, Any]] = {}
        page = 1
        while True:
            items, headers = self._request(
                "GET",
                "products",
                params={"per_page": 100, "page": page, "status": "any"},
            )
            if not isinstance(items, list) or not items:
                break
            for prod in items:
                pid = int(prod.get("id") or 0)
                sku = str(prod.get("sku") or "").strip()
                status = str(prod.get("status") or "publish")
                if pid and sku:
                    sku_map[sku] = {
                        "product_id": pid,
                        "variation_id": None,
                        "status": status,
                        "name": prod.get("name", ""),
                    }
                if prod.get("type") == "variable" and pid:
                    vpage = 1
                    while True:
                        vitems, _ = self._request(
                            "GET",
                            f"products/{pid}/variations",
                            params={"per_page": 100, "page": vpage},
                        )
                        if not isinstance(vitems, list) or not vitems:
                            break
                        for var in vitems:
                            vid = int(var.get("id") or 0)
                            vsku = str(var.get("sku") or "").strip()
                            if vid and vsku:
                                sku_map[vsku] = {
                                    "product_id": pid,
                                    "variation_id": vid,
                                    "status": status,
                                    "name": prod.get("name", ""),
                                }
                        if len(vitems) < 100:
                            break
                        vpage += 1
            total_pages = int(headers.get("X-WP-TotalPages") or headers.get("x-wp-totalpages") or 1)
            if page >= total_pages:
                break
            page += 1
        return sku_map

    def batch_products(
        self, create_list: List[Dict[str, Any]], update_list: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if create_list:
            payload["create"] = create_list
        if update_list:
            payload["update"] = update_list
        if not payload:
            return {"create": [], "update": []}
        data, _ = self._request("POST", "products/batch", payload=payload)
        return data if isinstance(data, dict) else {"create": [], "update": []}

    def batch_variations(self, parent_id: int, update_list: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not update_list:
            return {"update": []}
        data, _ = self._request("POST", f"products/{parent_id}/variations/batch", payload={"update": update_list})
        return data if isinstance(data, dict) else {"update": []}

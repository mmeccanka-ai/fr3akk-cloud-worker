"""Async client for KOSell Public API v1 (https://ru.kosell.store/api/v1)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger("KosellBot.KOSellAPI")


class KOSellAPIError(Exception):
    """Raised when KOSell API returns an error status."""

    def __init__(self, status_code: int, message: str, detail: Any = None) -> None:
        super().__init__(f"KOSell API HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message
        self.detail = detail


@dataclass
class KOSellBalance:
    balance_rub: float
    balance_usd: float
    username: str
    role: str
    user_id: int

    def for_currency(self, currency: str) -> float:
        return self.balance_usd if currency.upper() == "USD" else self.balance_rub


@dataclass
class KOSellProduct:
    id: int
    name: str
    price_per_hour_rub: float
    price_per_hour_usd: float
    available_accounts: int
    min_hours: int
    max_hours: int
    pricing_mode: str
    max_discount_percent: float

    @property
    def is_available(self) -> bool:
        return self.available_accounts > 0


@dataclass
class KOSellPriceQuote:
    product_id: int
    hours: int
    total_rub: float
    total_usd: float
    discount_percent: float
    pricing_mode: str

    def for_currency(self, currency: str) -> float:
        return self.total_usd if currency.upper() == "USD" else self.total_rub


@dataclass
class KOSellRental:
    rental_uid: str
    rental_number: str
    product_id: int
    product_name: str
    steam_login: str
    duration_hours: int
    price_paid_usd: float
    price_rub: float | None
    currency_used: str | None
    started_at: str
    expires_at: str
    status: str
    time_remaining_seconds: int
    delivery_state: str | None = None
    delivery_refunded: bool = False


@dataclass
class KOSellCredentials:
    steam_login: str
    steam_password: str


@dataclass
class KOSellSteamCode:
    success: bool
    code: str | None
    expires_in: int | None
    error: str | None


@dataclass
class KOSellExtendResult:
    success: bool
    rental_uid: str
    new_expires_at: str
    hours_added: int
    price_paid: float
    currency: str


class KOSellClient:
    """Async REST client for KOSell v1 endpoints with 429 Retry-After support."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://ru.kosell.store/api/v1",
        timeout: float = 20.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            headers={
                "X-API-Key": self.api_key,
                "Accept": "application/json",
                "User-Agent": "KosellRentalBot/1.0",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> KOSellClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        max_retries: int = 3,
    ) -> Any:
        headers = dict(extra_headers or {})
        last_exc: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                resp = await self._client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt < max_retries:
                    delay = min(1.5 * (2**attempt), 10.0)
                    logger.warning("Сетевая ошибка KOSell (%s), повтор через %.1fс...", exc, delay)
                    await asyncio.sleep(delay)
                    continue
                raise KOSellAPIError(0, f"Сетевая ошибка KOSell: {exc}") from exc

            if resp.status_code == 429 and attempt < max_retries:
                retry_after_raw = resp.headers.get("Retry-After", "2")
                try:
                    retry_after = max(1.0, min(float(retry_after_raw), 30.0))
                except ValueError:
                    retry_after = 2.0
                logger.warning("KOSell 429 rate limit, ждём %.1fс...", retry_after)
                await asyncio.sleep(retry_after)
                continue

            if resp.status_code >= 500 and attempt < max_retries and method.upper() == "GET":
                await asyncio.sleep(1.5 * (2**attempt))
                continue

            if resp.status_code >= 400:
                detail: Any = None
                message = resp.text[:300]
                try:
                    payload = resp.json()
                    detail = payload.get("detail", payload)
                    if isinstance(detail, str):
                        message = detail
                    elif isinstance(detail, dict):
                        message = str(detail.get("message") or detail.get("error") or detail)
                except Exception:
                    pass
                raise KOSellAPIError(resp.status_code, message, detail=detail)

            if not resp.content:
                return {}
            return resp.json()

        raise KOSellAPIError(0, f"Не удалось выполнить запрос к KOSell: {last_exc}")

    # ---------- Account ----------

    async def get_balance(self) -> KOSellBalance:
        data = await self._request("GET", "/account/balance")
        return KOSellBalance(
            balance_rub=float(data.get("balance_rub", 0.0)),
            balance_usd=float(data.get("balance_usd", 0.0)),
            username=str(data.get("username", "")),
            role=str(data.get("role", "")),
            user_id=int(data.get("user_id", 0)),
        )

    # ---------- Catalog & Pricing ----------

    async def list_products(
        self,
        *,
        search: str | None = None,
        currency: str = "RUB",
    ) -> list[KOSellProduct]:
        params: dict[str, Any] = {"currency": currency.upper()}
        if search:
            params["search"] = search
        items = await self._request("GET", "/rental/products", params=params)
        products: list[KOSellProduct] = []
        for item in items:
            products.append(
                KOSellProduct(
                    id=int(item["id"]),
                    name=str(item["name"]),
                    price_per_hour_rub=float(item.get("price_per_hour_rub", 0.0)),
                    price_per_hour_usd=float(item.get("price_per_hour_usd", 0.0)),
                    available_accounts=int(item.get("available_accounts", 0)),
                    min_hours=int(item.get("min_hours", 1)),
                    max_hours=int(item.get("max_hours", 24)),
                    pricing_mode=str(item.get("pricing_mode", "")),
                    max_discount_percent=float(item.get("max_discount_percent", 0.0)),
                )
            )
        return products

    async def calculate_price(self, product_id: int, hours: int) -> KOSellPriceQuote:
        data = await self._request(
            "POST",
            "/rental/calculate-price",
            json_body={"product_id": int(product_id), "hours": int(hours)},
        )
        return KOSellPriceQuote(
            product_id=int(data["product_id"]),
            hours=int(data["hours"]),
            total_rub=float(data["total_rub"]),
            total_usd=float(data["total_usd"]),
            discount_percent=float(data.get("discount_percent", 0.0)),
            pricing_mode=str(data.get("pricing_mode", "")),
        )

    async def calculate_extend_price(self, rental_uid: str, hours: int = 1) -> KOSellPriceQuote:
        """Quote extension price for an active rental via POST /api/v1/rental/calculate-extend-price."""
        data = await self._request(
            "POST",
            "/rental/calculate-extend-price",
            json_body={"rental_uid": str(rental_uid), "hours": int(hours)},
        )
        return KOSellPriceQuote(
            product_id=int(data["product_id"]),
            hours=int(data["hours"]),
            total_rub=float(data["total_rub"]),
            total_usd=float(data["total_usd"]),
            discount_percent=float(data.get("discount_percent", 0.0)),
            pricing_mode=str(data.get("pricing_mode", "")),
        )

    async def extend_rental(
        self,
        *,
        rental_uid: str,
        hours: int,
        currency: str = "RUB",
        idempotency_key: str | None = None,
        max_price: float | None = None,
    ) -> KOSellExtendResult:
        """Extend an active rental on KOSell via /extend-once (with max_price) or /extend."""
        body: dict[str, Any] = {
            "hours": int(hours),
            "currency": currency.upper(),
        }
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        if max_price is not None and max_price > 0:
            body["max_price"] = round(float(max_price), 4)
            path = f"/rental/{rental_uid}/extend-once"
        else:
            path = f"/rental/{rental_uid}/extend"

        data = await self._request("POST", path, json_body=body, extra_headers=headers)
        return KOSellExtendResult(
            success=bool(data.get("success", True)),
            rental_uid=str(data.get("rental_uid", rental_uid)),
            new_expires_at=str(data.get("new_expires_at", "")),
            hours_added=int(data.get("hours_added", hours)),
            price_paid=float(data.get("price_paid", 0.0)),
            currency=str(data.get("currency", currency)),
        )

    # ---------- Renting & Delivery ----------

    @staticmethod
    def _parse_rental(data: dict[str, Any]) -> KOSellRental:
        delivery = data.get("delivery") or {}
        return KOSellRental(
            rental_uid=str(data["rental_uid"]),
            rental_number=str(data.get("rental_number") or data["rental_uid"]),
            product_id=int(data["product_id"]),
            product_name=str(data["product_name"]),
            steam_login=str(data.get("steam_login", "")),
            duration_hours=int(data["duration_hours"]),
            price_paid_usd=float(data.get("price_paid", 0.0)),
            price_rub=float(data["price_rub"]) if data.get("price_rub") is not None else None,
            currency_used=data.get("currency_used"),
            started_at=str(data.get("started_at", "")),
            expires_at=str(data.get("expires_at", "")),
            status=str(data.get("status", "")),
            time_remaining_seconds=int(data.get("time_remaining_seconds", 0)),
            delivery_state=delivery.get("state") if isinstance(delivery, dict) else None,
            delivery_refunded=bool(delivery.get("refunded", False))
            if isinstance(delivery, dict)
            else False,
        )

    async def rent_account(
        self,
        *,
        product_id: int,
        duration_hours: int,
        currency: str = "RUB",
        idempotency_key: str,
        max_price: float | None = None,
        verify_before_issue: bool = True,
    ) -> KOSellRental:
        """Rent an account via /rental/rent-capped (if max_price set) or /rental/rent."""
        body: dict[str, Any] = {
            "product_id": int(product_id),
            "duration_hours": int(duration_hours),
            "currency": currency.upper(),
            "verify_before_issue": bool(verify_before_issue),
            "idempotency_key": idempotency_key,
        }
        headers = {"Idempotency-Key": idempotency_key}

        if max_price is not None and max_price > 0:
            body["max_price"] = round(float(max_price), 4)
            path = "/rental/rent-capped"
        else:
            path = "/rental/rent"

        data = await self._request("POST", path, json_body=body, extra_headers=headers)
        return self._parse_rental(data)

    async def wait_for_delivery_ready(
        self,
        rental_uid: str,
        *,
        timeout_seconds: float = 90.0,
        poll_interval: float = 3.0,
    ) -> dict[str, Any]:
        """Poll GET /rental/delivery/{rental_uid} until state is 'ready' or 'failed'."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        last_state: dict[str, Any] = {}

        while loop.time() < deadline:
            data = await self._request("GET", f"/rental/delivery/{rental_uid}")
            if isinstance(data, dict):
                last_state = data
                state = str(data.get("state", "")).lower()
                if state == "ready":
                    return data
                if state == "failed":
                    raise KOSellAPIError(
                        500,
                        f"Подготовка аккаунта не удалась (refunded={data.get('refunded')})",
                        detail=data,
                    )
            await asyncio.sleep(poll_interval)

        raise KOSellAPIError(504, "Таймаут ожидания подготовки аккаунта на KOSell", detail=last_state)

    async def get_credentials(self, rental_uid: str) -> KOSellCredentials:
        data = await self._request("GET", f"/rental/{rental_uid}/credentials")
        return KOSellCredentials(
            steam_login=str(data["steam_login"]),
            steam_password=str(data["steam_password"]),
        )

    async def get_steam_code(self, rental_uid: str) -> KOSellSteamCode:
        data = await self._request("GET", f"/rental/{rental_uid}/code")
        return KOSellSteamCode(
            success=bool(data.get("success", False)),
            code=data.get("code"),
            expires_in=data.get("expires_in"),
            error=data.get("error"),
        )

    async def get_rockstar_code(self, rental_uid: str) -> dict[str, Any]:
        return await self._request("POST", f"/rental/{rental_uid}/rockstar-code")

    async def list_active_rentals(self) -> list[KOSellRental]:
        items = await self._request("GET", "/rental/active")
        return [self._parse_rental(item) for item in items]

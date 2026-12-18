from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx2 as httpx

from .config import Settings, get_settings


logger = logging.getLogger(__name__)


class TrendyolError(RuntimeError):
    pass


class TrendyolAuthError(TrendyolError):
    pass


class TrendyolTransientError(TrendyolError):
    pass


class TrendyolRejectedError(TrendyolError):
    pass


class TrendyolQuestionClosedError(TrendyolRejectedError):
    pass


class TrendyolSafetyError(TrendyolError):
    """Raised before I/O when a write is not provably confined to official Stage."""


@dataclass(frozen=True)
class LiveStock:
    barcode: str
    quantity: int

    @property
    def available(self) -> bool:
        return self.quantity > 0


class TrendyolClient:
    def __init__(self, settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings or get_settings()
        self._client = httpx.AsyncClient(
            base_url=self.settings.trendyol_base_url,
            auth=httpx.BasicAuth(
                self.settings.trendyol_api_key,
                self.settings.trendyol_api_secret,
            ),
            headers={
                "User-Agent": self.settings.trendyol_user_agent or "Demo StoreAI-Unconfigured",
                "Accept": "application/json",
            },
            timeout=httpx.Timeout(25.0),
            transport=transport,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = await self._client.request(method, path, **kwargs)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise TrendyolTransientError("Trendyol ağına ulaşılamadı") from exc
        if response.status_code in (401, 403):
            raise TrendyolAuthError("Trendyol yetkilendirmesi reddedildi")
        if response.status_code == 429 or response.status_code >= 500:
            raise TrendyolTransientError(f"Trendyol geçici hata: HTTP {response.status_code}")
        if response.status_code >= 400:
            safe_message = "Trendyol isteği reddedildi"
            try:
                data = response.json()
                safe_message = str(data.get("message") or data.get("errors") or safe_message)[:500]
            except ValueError:
                pass
            raise TrendyolRejectedError(safe_message)
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise TrendyolTransientError("Trendyol geçersiz JSON döndürdü") from exc

    def _seller_path(self, suffix: str) -> str:
        return f"/integration/{suffix.format(seller_id=self.settings.trendyol_seller_id)}"

    async def list_waiting_questions(self) -> list[dict[str, Any]]:
        return await self.list_questions_by_status("WAITING_FOR_ANSWER")

    async def list_questions_by_status(
        self,
        status: str,
        *,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        order_by: str = "CreatedDate",
    ) -> list[dict[str, Any]]:
        path = self._seller_path("qna/sellers/{seller_id}/questions/filter")
        page = 0
        results: list[dict[str, Any]] = []
        params: dict[str, Any] = {
            "status": status,
            "orderByField": order_by,
            "orderByDirection": "ASC",
            "size": 200,
        }
        if start_at is not None or end_at is not None:
            finish = end_at or datetime.now(timezone.utc)
            begin = start_at or finish - timedelta(days=14)
            if finish.tzinfo is None:
                finish = finish.replace(tzinfo=timezone.utc)
            if begin.tzinfo is None:
                begin = begin.replace(tzinfo=timezone.utc)
            begin = max(begin, finish - timedelta(days=14))
            params["startDate"] = int(begin.timestamp() * 1000)
            params["endDate"] = int(finish.timestamp() * 1000)
        while True:
            page_params = {**params, "page": page}
            data = await self._request(
                "GET",
                path,
                params=page_params,
            )
            content = data.get("content") or data.get("questions") or []
            results.extend(item for item in content if isinstance(item, dict))
            total_pages = int(data.get("totalPages") or 1)
            if page + 1 >= total_pages or not content:
                break
            page += 1
        return results

    async def get_question(self, question_id: str) -> dict[str, Any]:
        path = self._seller_path(f"qna/sellers/{{seller_id}}/questions/{question_id}")
        return await self._request("GET", path)

    async def answer_question(self, question_id: str, text: str) -> dict[str, Any]:
        path = self._seller_path(f"qna/sellers/{{seller_id}}/questions/{question_id}/answers")
        return await self._request("POST", path, json={"text": text})

    async def create_stage_question(
        self,
        *,
        text: str,
        content_id: str,
        user_id: int,
        show_user_name: bool = False,
        user_full_name: str | None = None,
        channel_id: int = 1,
    ) -> dict[str, Any]:
        """Create a synthetic customer question, but only on Trendyol's official Stage host."""
        if (
            self.settings.trendyol_env.casefold() != "stage"
            or str(self._client.base_url).rstrip("/")
            != "https://stageapigw.trendyol.com"
        ):
            raise TrendyolSafetyError(
                "Sentetik soru yalnız resmi Trendyol Stage adresinde oluşturulabilir"
            )
        cleaned_text = " ".join(str(text).split()).strip()
        cleaned_content_id = str(content_id).strip()
        if not cleaned_text or not cleaned_content_id or int(user_id) <= 0:
            raise TrendyolSafetyError("Stage soru metni, contentId ve userId zorunludur")
        payload: dict[str, Any] = {
            "text": cleaned_text,
            "contentId": cleaned_content_id,
            "userId": int(user_id),
            "showUserName": bool(show_user_name),
            "channelId": int(channel_id),
        }
        if show_user_name and user_full_name:
            payload["userFullName"] = " ".join(str(user_full_name).split()).strip()[:100]
        path = self._seller_path("qna/sellers/{seller_id}/questions")
        return await self._request("POST", path, json=payload)

    async def list_approved_products(self) -> list[dict[str, Any]]:
        path = self._seller_path("product/sellers/{seller_id}/products/approved")
        page = 0
        next_page_token: str | None = None
        results: list[dict[str, Any]] = []
        while True:
            params: dict[str, Any] = {"size": 100}
            if next_page_token:
                params["nextPageToken"] = next_page_token
            else:
                params["page"] = page
            data = await self._request("GET", path, params=params)
            content = data.get("content") or []
            results.extend(item for item in content if isinstance(item, dict))
            total_pages = int(data.get("totalPages") or 1)
            if next_page_token:
                new_token = data.get("nextPageToken")
                if not content or not new_token or new_token == next_page_token:
                    break
                next_page_token = str(new_token)
                continue
            if page + 1 >= total_pages or not content:
                break
            # Product V2 normal kataloglarda page/size kullanır. nextPageToken
            # yalnız page x size sınırı olan 10.000 kayıttan sonrası içindir.
            if (page + 1) * 100 >= 10_000:
                token = data.get("nextPageToken")
                if not token:
                    break
                next_page_token = str(token)
                continue
            page += 1
        return results

    async def get_live_stock(self, barcode: str) -> LiveStock:
        path = self._seller_path("product/sellers/{seller_id}/products/approved/inventory-and-price")
        data = await self._request("GET", path, params={"barcode": barcode, "size": 100})
        for content in data.get("content") or []:
            for variant in content.get("variants") or []:
                if str(variant.get("barcode")) == barcode and variant.get("quantity") is not None:
                    return LiveStock(barcode=barcode, quantity=int(variant["quantity"]))
        raise TrendyolTransientError("Canlı stok kaydı bulunamadı")

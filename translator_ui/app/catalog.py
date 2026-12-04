"""Live model catalogs for OpenAI-compatible translation providers."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from threading import Lock

import httpx

from app.config import ModelSettings, ProviderSettings, Settings
from app.providers.acp import AcpManager, AcpProvider
from app.providers.base import TranslationProviderError

logger = logging.getLogger("uvicorn.error")


class ProviderCatalogStore:
    """Refresh live model ids without replacing the last known catalog on failure."""

    def __init__(
        self,
        settings: Settings,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        initial_catalog: bool = False,
        acp_manager: AcpManager | None = None,
    ) -> None:
        self._lock = Lock()
        self._acp_manager = acp_manager
        self._client_factory = client_factory or (
            lambda: httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), trust_env=True)
        )
        self._catalog = (
            {provider.id: provider.selectable_models for provider in settings.selectable_providers}
            if initial_catalog
            else {}
        )
        self._generation = 1

    def current(self) -> tuple[dict[str, tuple[ModelSettings, ...]], int]:
        with self._lock:
            return dict(self._catalog), self._generation

    async def refresh(self, settings: Settings) -> tuple[dict[str, tuple[ModelSettings, ...]], int]:
        """Query every provider and retain its previous entry if its query fails."""
        previous, _ = self.current()
        refreshed: dict[str, tuple[ModelSettings, ...]] = {}
        logger.info("Refreshing model catalogs.")
        async with self._client_factory() as client:
            for provider in settings.openai_compatible_providers:
                started = time.monotonic()
                logger.info("Refreshing model catalog for provider %s.", provider.id)
                try:
                    response = await client.get(provider.model_url, headers=self._headers(provider))
                    response.raise_for_status()
                    raw_models = response.json().get("data")
                    if not isinstance(raw_models, list):
                        raise ValueError("model catalog data must be a list")
                    ids = sorted(
                        {
                            item["id"].strip()
                            for item in raw_models
                            if isinstance(item, dict)
                            and isinstance(item.get("id"), str)
                            and item["id"].strip()
                        }
                    )
                    refreshed[provider.id] = tuple(
                        provider.model_for_catalog(model_id) for model_id in ids
                    )
                    logger.info(
                        "Model catalog for provider %s contains %d model(s) (%.1f s).",
                        provider.id,
                        len(ids),
                        time.monotonic() - started,
                    )
                except (httpx.HTTPError, ValueError, TypeError) as error:
                    logger.warning(
                        "Model catalog refresh failed for provider %s after %.1f s: %s",
                        provider.id,
                        time.monotonic() - started,
                        error,
                    )
                    if provider.id in previous:
                        refreshed[provider.id] = previous[provider.id]
        for provider in settings.selectable_providers:
            if provider.kind != "acp":
                continue
            started = time.monotonic()
            logger.info("Refreshing ACP model catalog for provider %s.", provider.id)
            try:
                refreshed[provider.id] = await (
                    self._acp_manager.discover_models(provider)
                    if self._acp_manager
                    else AcpProvider(provider).discover_models()
                )
                logger.info(
                    "ACP model catalog for provider %s contains %d model(s) (%.1f s).",
                    provider.id,
                    len(refreshed[provider.id]),
                    time.monotonic() - started,
                )
            except TranslationProviderError as error:
                logger.warning(
                    "ACP model catalog refresh failed for provider %s after %.1f s: %s",
                    provider.id,
                    time.monotonic() - started,
                    error,
                )
                if provider.id in previous:
                    refreshed[provider.id] = previous[provider.id]
        with self._lock:
            self._catalog = refreshed
            self._generation += 1
            return dict(self._catalog), self._generation

    @staticmethod
    def _headers(provider: ProviderSettings) -> dict[str, str]:
        return {"Authorization": f"Bearer {provider.api_key}"} if provider.api_key else {}

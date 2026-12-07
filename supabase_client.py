"""Shared asynchronous Supabase REST client for application data."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

TABLES = frozenset(
    {"users", "campaigns", "social_verifications", "submissions", "campaign_members"}
)
RPCS = frozenset(
    {"record_social_verification_attempt", "set_social_verification_status"}
)


class SupabaseQueryError(RuntimeError):
    """Raised when a Supabase REST query returns an error."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def _value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _quoted(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _filter_value(value: object) -> str:
    if isinstance(value, str):
        return _quoted(value)
    return _value(value)


class SupabaseClient:
    """Single shared client that executes and checks every Supabase table query."""

    def __init__(
        self,
        url: str,
        service_role_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/rest/v1/",
            headers={
                "apikey": service_role_key,
                "Authorization": f"Bearer {service_role_key}",
                "Content-Type": "application/json",
            },
            transport=transport,
            timeout=20.0,
        )

    async def _request(
        self,
        method: str,
        table: str,
        *,
        params: Mapping[str, str] | None = None,
        payload: Mapping[str, object] | None = None,
        prefer: str | None = None,
    ) -> list[dict[str, Any]]:
        if table not in TABLES and table not in RPCS:
            raise ValueError(f"Unsupported Supabase table: {table}")

        endpoint = f"rpc/{table}" if table in RPCS else table
        headers = {"Prefer": prefer} if prefer else None
        try:
            response = await self._http.request(
                method,
                endpoint,
                params=params,
                json=payload,
                headers=headers,
            )
        except httpx.HTTPError:
            logger.exception("Supabase query failed: %s %s", method, table)
            raise

        try:
            body: Any = response.json() if response.content else []
        except ValueError as exc:
            if response.is_error:
                body = response.text
            else:
                logger.error("Supabase query returned invalid JSON: %s %s", method, table)
                raise SupabaseQueryError(
                    f"Invalid JSON response from Supabase table {table}"
                ) from exc

        response_error = getattr(response, "error", None)
        body_error = body.get("error") if isinstance(body, dict) else None
        if response.is_error or response_error or body_error:
            error = response_error or body_error or body
            code = body.get("code") if isinstance(body, dict) else None
            logger.error(
                "Supabase query returned an error: %s %s (status=%d, code=%s): %s",
                method,
                table,
                response.status_code,
                code,
                error,
            )
            raise SupabaseQueryError(str(error), code=code)

        if body is None:
            return []
        if isinstance(body, dict):
            return [body]
        if isinstance(body, list):
            return body

        logger.error("Supabase query returned an unexpected response: %s %s", method, table)
        raise SupabaseQueryError(f"Unexpected response type from Supabase table {table}")

    async def select(
        self,
        table: str,
        *,
        filters: Mapping[str, object] | None = None,
        gte: Mapping[str, object] | None = None,
        ilike: Mapping[str, str] | None = None,
        in_filters: Mapping[str, Sequence[object]] | None = None,
        order_by: tuple[str, bool] | None = None,
        limit: int | None = None,
        columns: str = "*",
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {"select": columns}
        params.update(
            {key: f"eq.{_filter_value(value)}" for key, value in (filters or {}).items()}
        )
        params.update(
            {key: f"gte.{_filter_value(value)}" for key, value in (gte or {}).items()}
        )
        params.update(
            {key: f"ilike.{_quoted(value)}" for key, value in (ilike or {}).items()}
        )
        for key, values in (in_filters or {}).items():
            encoded = ",".join(
                _quoted(_value(value))
                if isinstance(value, str)
                else _value(value)
                for value in values
            )
            params[key] = f"in.({encoded})"
        if order_by is not None:
            column, descending = order_by
            params["order"] = f"{column}.{'desc' if descending else 'asc'}"
        if limit is not None:
            params["limit"] = str(limit)
        return await self._request("GET", table, params=params)

    async def insert(
        self,
        table: str,
        values: Mapping[str, object],
    ) -> dict[str, Any]:
        rows = await self._request(
            "POST",
            table,
            payload=values,
            prefer="return=representation",
        )
        if not rows:
            raise SupabaseQueryError(f"Supabase did not return the inserted {table} row")
        return rows[0]

    async def upsert(
        self,
        table: str,
        values: Mapping[str, object],
        *,
        on_conflict: str,
    ) -> dict[str, Any]:
        rows = await self._request(
            "POST",
            table,
            params={"on_conflict": on_conflict},
            payload=values,
            prefer="resolution=merge-duplicates,return=representation",
        )
        if not rows:
            raise SupabaseQueryError(f"Supabase did not return the upserted {table} row")
        return rows[0]

    async def update(
        self,
        table: str,
        values: Mapping[str, object],
        *,
        filters: Mapping[str, object],
    ) -> list[dict[str, Any]]:
        params = {key: f"eq.{_filter_value(value)}" for key, value in filters.items()}
        return await self._request(
            "PATCH",
            table,
            params=params,
            payload=values,
            prefer="return=representation",
        )

    async def rpc(
        self,
        function: str,
        params: Mapping[str, object],
    ) -> list[dict[str, Any]]:
        """Call an approved transactional verification function and check its response."""
        return await self._request("POST", function, payload=params)

    async def close(self) -> None:
        await self._http.aclose()

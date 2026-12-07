"""In-memory Supabase table fake used only by the automated tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from supabase_client import SupabaseQueryError


class FakeSupabaseDatabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "users": [],
            "campaigns": [],
            "social_verifications": [],
            "submissions": [],
            "campaign_members": [],
        }
        self.next_ids = {
            "campaigns": 1,
            "social_verifications": 1,
            "submissions": 1,
        }

    @asynccontextmanager
    async def session(self) -> AsyncIterator[FakeSupabaseDatabase]:
        yield self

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
        rows = list(self.tables[table])
        for key, value in (filters or {}).items():
            rows = [row for row in rows if row.get(key) == value]
        for key, value in (gte or {}).items():
            threshold = self._datetime(value)
            rows = [
                row
                for row in rows
                if self._datetime(row.get(key)) is not None
                and self._datetime(row[key]) >= threshold
            ]
        for key, values in (in_filters or {}).items():
            rows = [row for row in rows if row.get(key) in values]
        if ilike:
            for key, value in ilike.items():
                needle = value.strip("%").casefold()
                rows = [row for row in rows if needle in str(row.get(key, "")).casefold()]
        if order_by:
            key, descending = order_by
            rows.sort(key=lambda row: row.get(key) or "", reverse=descending)
        if limit is not None:
            rows = rows[:limit]
        return [dict(row) for row in rows]

    async def insert(self, table: str, values: Mapping[str, object]) -> dict[str, Any]:
        row = dict(values)
        if table in self.next_ids:
            row.setdefault("id", self.next_ids[table])
            self.next_ids[table] = max(self.next_ids[table], int(row["id"]) + 1)
        if table == "users":
            row.setdefault("created_at", datetime.now().astimezone().isoformat())
            row.setdefault("social_verification_status", "pending")
            row.setdefault("social_verification_attempts", 0)
        elif table == "campaigns":
            row.setdefault("created_at", datetime.now().astimezone().isoformat())
            row.setdefault("description", "")
            row.setdefault("platform", "ANY")
            row.setdefault("requirements", "")
            row.setdefault("reward_details", "")
            row.setdefault("starts_at", None)
            row.setdefault("ends_at", None)
            row.setdefault("created_by", None)
            row.setdefault("cpm", 0)
            row.setdefault("platforms", [row.get("platform", "ANY")])
            row.setdefault("platform_rates", {})
            row.setdefault("brief_url", None)
            row.setdefault("banner_image_url", None)
        elif table == "social_verifications":
            row.setdefault("created_at", datetime.now().astimezone().isoformat())
            row.setdefault("verification_attempts", 0)
            row.setdefault("status_updated_at", datetime.now(timezone.utc).isoformat())
            row.setdefault("verified_at", None)
        elif table == "submissions":
            row.setdefault("status", "PENDING")
            row.setdefault("submitted_at", datetime.now(timezone.utc).isoformat())
            row.setdefault("reviewed_by", None)
            row.setdefault("reviewed_at", None)
            row.setdefault("rejection_reason", None)
        elif table == "campaign_members":
            row.setdefault("status", "JOINED")
            row.setdefault("joined_at", datetime.now(timezone.utc).isoformat())
        self._check_unique(table, row)
        self.tables[table].append(row)
        return dict(row)

    async def upsert(
        self,
        table: str,
        values: Mapping[str, object],
        *,
        on_conflict: str,
    ) -> dict[str, Any]:
        conflict_fields = on_conflict.split(",")
        for row in self.tables[table]:
            if all(row.get(field) == values.get(field) for field in conflict_fields):
                row.update(values)
                return dict(row)
        return await self.insert(table, values)

    async def update(
        self,
        table: str,
        values: Mapping[str, object],
        *,
        filters: Mapping[str, object],
    ) -> list[dict[str, Any]]:
        updated = []
        for row in self.tables[table]:
            if all(row.get(key) == value for key, value in filters.items()):
                candidate = {**row, **values}
                self._check_unique(table, candidate, ignore=row)
                row.update(values)
                updated.append(dict(row))
        return updated

    async def rpc(
        self,
        function: str,
        params: Mapping[str, object],
    ) -> list[dict[str, Any]]:
        account_id = int(params["p_account_id"])
        discord_id = int(params["p_discord_id"])
        account = next(
            (
                row
                for row in self.tables["social_verifications"]
                if int(row["id"]) == account_id and int(row["discord_id"]) == discord_id
            ),
            None,
        )
        if account is None:
            return []

        now = datetime.now(timezone.utc).isoformat()
        if function == "record_social_verification_attempt":
            if account.get("verification_status") == "verified":
                return []
            account["verification_attempts"] = int(account.get("verification_attempts") or 0) + 1
            account["last_attempt_at"] = now
            user = next(
                row for row in self.tables["users"] if int(row["discord_id"]) == discord_id
            )
            user["social_verification_attempts"] = (
                int(user.get("social_verification_attempts") or 0) + 1
            )
            user["last_social_verification_attempt_at"] = now
            return [dict(account)]

        if function == "set_social_verification_status":
            status = str(params["p_status"])
            if status not in {"pending", "verified", "failed", "needs_review"}:
                raise ValueError(f"Unsupported verification status: {status}")
            if account.get("verification_status") != "verified" or status == "verified":
                candidate = {
                    **account,
                    "verification_status": status,
                    "is_verified": status == "verified",
                    "status_updated_at": now,
                    "verified_at": now if status == "verified" else None,
                }
                self._check_unique("social_verifications", candidate, ignore=account)
                account.update(candidate)
            user = next(
                row for row in self.tables["users"] if int(row["discord_id"]) == discord_id
            )
            user_accounts = [
                row
                for row in self.tables["social_verifications"]
                if int(row["discord_id"]) == discord_id
            ]
            statuses = {row.get("verification_status", "pending") for row in user_accounts}
            user["social_verification_status"] = (
                "verified"
                if "verified" in statuses
                else "needs_review"
                if "needs_review" in statuses
                else "failed"
                if "failed" in statuses
                else "pending"
            )
            user["social_verification_updated_at"] = now
            return [dict(account)]

        raise ValueError(f"Unsupported fake Supabase RPC: {function}")

    @staticmethod
    def _datetime(value: object) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return None

    def _check_unique(
        self,
        table: str,
        candidate: Mapping[str, object],
        *,
        ignore: Mapping[str, object] | None = None,
    ) -> None:
        unique_keys = {
            "users": (("discord_id",),),
            "campaigns": (("name",),),
            "social_verifications": (),
            "submissions": (("normalized_url",),),
            "campaign_members": (("campaign_id", "discord_id"),),
        }
        for fields in unique_keys[table]:
            if any(
                row is not ignore
                and all(row.get(field) == candidate.get(field) for field in fields)
                for row in self.tables[table]
            ):
                raise SupabaseQueryError("duplicate key", code="23505")
        if table == "social_verifications" and candidate.get("verification_status") == "verified":
            for row in self.tables[table]:
                if (
                    row is not ignore
                    and row.get("verification_status") == "verified"
                    and row.get("platform") == candidate.get("platform")
                    and row.get("handle") == candidate.get("handle")
                ):
                    raise SupabaseQueryError("duplicate verified handle", code="23505")

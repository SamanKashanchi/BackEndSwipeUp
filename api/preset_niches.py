"""Preset niches: fixed creator lists a channel can pick (SwipeUp Animation).

GET /niches                              active niches with their creators
GET /account/{account_id}/preset-niches  this channel's picked niche ids
PUT /account/{account_id}/preset-niches  replace them ({"niche_ids": [...]})

A niche is just a named list of creators (preset_niche_creators). Picking
one adds those creators' videos to the channel's /feed. They are NOT added
to account_creators, so they never show up as the user's own creators.
No embeddings, no classification. Tables: migrations/0034_preset_niches.sql.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import refresh_trigger
from auth import assert_account_owner, verify_id_token
from db import get_pool

log = logging.getLogger("swipeup.preset_niches")

router = APIRouter()

MAX_NICHES_PER_ACCOUNT = 20


class SetNichesBody(BaseModel):
    niche_ids: list[str] = Field(default_factory=list, max_length=MAX_NICHES_PER_ACCOUNT)


def clean_niche_ids(raw: list[str]) -> list[str]:
    """Strip, drop empties and duplicates, keep order."""
    out: list[str] = []
    for n in raw or []:
        s = (n or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _picked(cur, account_id: str) -> list[str]:
    cur.execute(
        "SELECT apn.niche_id"
        "  FROM account_preset_niches apn"
        "  JOIN preset_niches pn ON pn.niche_id = apn.niche_id"
        " WHERE apn.account_id = %s AND pn.active"
        " ORDER BY pn.sort_order, pn.niche_id",
        (account_id,),
    )
    return [r[0] for r in cur.fetchall()]


@router.get("/niches")
def list_niches(uid: str = Depends(verify_id_token)) -> dict:
    """Active preset niches, in display order, each with its creators."""
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pn.niche_id, pn.name,"
                "       c.creator_id, c.platform, c.handle, c.creator_name, c.profile_picture_url"
                "  FROM preset_niches pn"
                "  LEFT JOIN preset_niche_creators pnc ON pnc.niche_id = pn.niche_id"
                "  LEFT JOIN creators c ON c.creator_id = pnc.creator_id"
                " WHERE pn.active"
                " ORDER BY pn.sort_order, pn.niche_id, pnc.sort_order, c.handle",
            )
            rows = cur.fetchall()

    niches: list[dict] = []
    by_id: dict[str, dict] = {}
    for niche_id, name, creator_id, platform, handle, creator_name, pic in rows:
        n = by_id.get(niche_id)
        if n is None:
            n = {"niche_id": niche_id, "name": name, "creators": []}
            by_id[niche_id] = n
            niches.append(n)
        if creator_id:
            n["creators"].append({
                "creator_id": creator_id,
                "platform": platform,
                "handle": handle,
                "creator_name": creator_name,
                "profile_picture_url": pic,
            })
    return {"niches": niches}


@router.get("/account/{account_id}/preset-niches")
def get_account_niches(account_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            return {"niche_ids": _picked(cur, account_id)}


@router.put("/account/{account_id}/preset-niches")
def set_account_niches(
    account_id: str,
    body: SetNichesBody,
    uid: str = Depends(verify_id_token),
) -> dict:
    """Replace this channel's picked niches. Unknown or inactive ids -> 400."""
    assert_account_owner(account_id, uid)
    niche_ids = clean_niche_ids(body.niche_ids)

    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM accounts WHERE account_id = %s", (account_id,))
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="account not found")

            if niche_ids:
                cur.execute(
                    "SELECT niche_id FROM preset_niches"
                    " WHERE active AND niche_id = ANY(%s::text[])",
                    (niche_ids,),
                )
                known = {r[0] for r in cur.fetchall()}
                unknown = [n for n in niche_ids if n not in known]
                if unknown:
                    raise HTTPException(status_code=400, detail=f"unknown niche_id: {unknown[0]}")

            cur.execute(
                "DELETE FROM account_preset_niches"
                " WHERE account_id = %s AND NOT (niche_id = ANY(%s::text[]))",
                (account_id, niche_ids),
            )
            for niche_id in niche_ids:
                cur.execute(
                    "INSERT INTO account_preset_niches (account_id, niche_id)"
                    " VALUES (%s, %s) ON CONFLICT (account_id, niche_id) DO NOTHING",
                    (account_id, niche_id),
                )

            # Any picked niche creator still without videos? Start the scraper
            # now instead of waiting for the scheduled run (same as add-creator).
            never_scraped = False
            if niche_ids:
                cur.execute(
                    "SELECT 1 FROM preset_niche_creators pnc"
                    "  JOIN creators c ON c.creator_id = pnc.creator_id"
                    " WHERE pnc.niche_id = ANY(%s::text[])"
                    "   AND c.last_scraped_at IS NULL AND c.last_failure_at IS NULL"
                    " LIMIT 1",
                    (niche_ids,),
                )
                never_scraped = cur.fetchone() is not None

            picked = _picked(cur, account_id)
        conn.commit()

    if never_scraped:
        refresh_trigger.request_refresh(reason=f"preset_niches:{account_id}")

    log.info("set_account_niches: account=%s niches=%s", account_id, picked)
    return {"niche_ids": picked}

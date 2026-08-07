"""Actor entrypoint: Google Ads Transparency Center -> dataset, with a persistent cache.

Two ways in, and they compose: give `advertisers` (ids or Transparency Center URLs) to pull ads
directly, or `keywords` to look advertisers up by name first. A keyword run always emits its
advertiser matches as rows too, so a caller who only wanted the ids never has to pay for creatives.

Contract with the caller, stated plainly:
  * Every item carries ``fromCache`` so you can see what you got.
  * An advertiser that fails does NOT fail the run — it is pushed as an item with ``error``, so a
    20-advertiser job returns 19 good advertisers instead of nothing.
  * **Zero ads is a real answer, not an error.** Google keeps advertisers whose ads have stopped
    running, and its own declared count still shows them; measured, 3 of 20 advertisers returned no
    creatives for that reason. Those come back as a row with ``adCount: 0`` and the declared count
    beside it, never as a silent gap.
"""

from __future__ import annotations

import asyncio

from apify import Actor

from .ads import AdsBlocked, AdsClient, AdsError, advertiser_id
from .cache import DEFAULT_STORE, ResultCache, cache_key


async def _charge(event: str, count: int = 1) -> None:
    """Charge a pay-per-event unit. No-ops when the Actor is not monetized (local runs), because a
    charging failure must never lose data the caller already paid compute for."""
    if count <= 0:
        return
    try:
        await Actor.charge(event_name=event, count=count)
    except Exception as exc:
        Actor.log.debug("charge(%s x%d) skipped: %s", event, count, exc)


async def main() -> None:
    async with Actor:
        cfg = await Actor.get_input() or {}

        raw_advertisers = [
            str(a).strip() for a in (cfg.get("advertisers") or []) if str(a).strip()
        ]
        keywords = [
            str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()
        ]
        max_ads = int(cfg.get("maxAdsPerAdvertiser") or 100)
        per_keyword = int(cfg.get("advertisersPerKeyword") or 5)
        region = cfg.get("region")
        region = int(region) if str(region or "").strip().isdigit() else None
        max_age = float(cfg.get("cacheMaxAgeMinutes", 360)) * 60.0
        min_gap = float(cfg.get("minRequestGapSeconds") or 1.1)
        fetch_ads = bool(cfg.get("fetchAds", True))

        if not raw_advertisers and not keywords:
            raise ValueError(
                "Nothing to do: provide `advertisers` (AR… ids or Transparency Center URLs) "
                "and/or `keywords` to search advertisers by name."
            )

        # An unparseable advertiser is the caller's typo, and failing the whole run over it would be
        # the wrong trade — report it as a row and carry on with the rest.
        advertisers, bad = [], []
        for a in raw_advertisers:
            (advertisers if advertiser_id(a) else bad).append(advertiser_id(a) or a)

        # Charged once per run: session setup and the cache lookup happen regardless of results.
        # Pricing this event without emitting it is why the first priced run reported 0.
        await _charge("actor-start")

        store = await Actor.open_key_value_store(name=DEFAULT_STORE)
        cache = ResultCache(store, max_age)

        proxy_cfg = None
        if cfg.get("useApifyProxy", True):
            try:
                proxy_cfg = await Actor.create_proxy_configuration(
                    groups=cfg.get("apifyProxyGroups") or None,
                    country_code=cfg.get("apifyProxyCountry") or None,
                )
            except Exception as exc:
                Actor.log.warning(
                    "Apify Proxy unavailable (%s) — continuing on the run's own IP, which Google "
                    "will rate-limit sooner",
                    exc,
                )

        session_seq = 0

        async def new_client() -> AdsClient:
            nonlocal session_seq
            session_seq += 1
            url = None
            if proxy_cfg is not None:
                try:
                    url = await proxy_cfg.new_url("atc%d" % session_seq)
                except Exception as exc:
                    Actor.log.warning("could not get a proxy URL: %s", exc)
            return AdsClient(min_gap=min_gap, proxy_url=url)

        client = await new_client()
        rotations = 0

        async def with_rotation(fn_name, *args, **kw):
            """Run a blocking client call; on a rate-limit swap to a fresh IP and retry once.

            Rotating costs one proxy session. Waiting costs billed compute — on Apify that is paid
            idle time — so rotation is the cheaper answer whenever a proxy exists. Measured: ~25
            requests from a single residential IP earned a 429 on this endpoint.
            """
            nonlocal client, rotations
            try:
                return await asyncio.to_thread(
                    lambda: getattr(client, fn_name)(*args, **kw)
                )
            except AdsBlocked:
                if proxy_cfg is None:
                    raise
                rotations += 1
                Actor.log.info(
                    "rate-limited — rotating to a fresh IP instead of waiting"
                )
                client = await new_client()
                return await asyncio.to_thread(
                    lambda: getattr(client, fn_name)(*args, **kw)
                )

        for a in bad:
            Actor.log.warning("not an advertiser id or URL, skipped: %s", a)
            await Actor.push_data(
                {
                    "input": a,
                    "error": "not an advertiser id (expected AR… or a Transparency Center URL)",
                    "fromCache": False,
                }
            )

        # ---- keyword lookup ------------------------------------------------------------------
        declared = {}
        for kw in keywords:
            key = cache_key("advertisers", kw=kw.lower(), n=per_keyword)
            payload = await cache.get(key)
            cached = payload is not None
            if not cached:
                try:
                    payload = {
                        "rows": await with_rotation(
                            "search_advertisers", kw, per_keyword
                        )
                    }
                    await cache.put(key, payload)
                except AdsError as exc:
                    Actor.log.warning("keyword %r failed: %s", kw, exc)
                    await Actor.push_data(
                        {"keyword": kw, "error": str(exc), "fromCache": False}
                    )
                    continue
            rows = (payload.get("rows") or [])[:per_keyword]
            for r in rows:
                declared[r["advertiserId"]] = r.get("declaredAdCount")
                if r["advertiserId"] not in advertisers:
                    advertisers.append(r["advertiserId"])
                await Actor.push_data({"keyword": kw, "fromCache": cached, **r})
            await _charge("advertiser", len(rows))

        if not fetch_ads:
            Actor.log.info(
                "fetchAds is off — %d advertiser(s) resolved, no creatives fetched",
                len(advertisers),
            )
            return

        # ---- creatives -----------------------------------------------------------------------
        ok = failed = total = 0
        for adv in advertisers:
            key = cache_key("creatives", adv=adv, max=max_ads, region=region)
            payload = await cache.get(key)
            cached = payload is not None

            if not cached:
                ads, token = [], None
                try:
                    while True:
                        page, token = await with_rotation(
                            "creatives_page",
                            adv,
                            min(40, max_ads - len(ads)),
                            token,
                            region,
                        )
                        ads.extend(page)
                        # `token` going None is Google saying "that is all" — the only correct stop
                        # condition. A fixed page count would truncate a big advertiser and waste
                        # requests on a small one.
                        if not token or not page or len(ads) >= max_ads:
                            break
                    await cache.put(key, {"ads": ads[:max_ads]})
                    payload = {"ads": ads[:max_ads]}
                except AdsError as exc:
                    Actor.log.warning("advertiser %s failed: %s", adv, exc)
                    failed += 1
                    await Actor.push_data(
                        {"advertiserId": adv, "error": str(exc), "fromCache": False}
                    )
                    continue

            ads = payload.get("ads") or []
            total += len(ads)
            ok += 1

            if ads:
                for ad in ads:
                    await Actor.push_data({"fromCache": cached, **ad})
            else:
                # Explicit "no live ads" row. Silence here would read as a scraper failure.
                await Actor.push_data(
                    {
                        "advertiserId": adv,
                        "adCount": 0,
                        "declaredAdCount": declared.get(adv),
                        "note": "advertiser has no ads currently served in the Transparency Center",
                        "fromCache": cached,
                    }
                )
            await _charge("ad", len(ads))

        Actor.log.info(
            "done: %d advertiser(s), %d ads, %d failed | cache %d/%d hits (%.0f%%) | "
            "%d request(s) to Google, %d proxy session(s), %d rotation(s)",
            ok,
            total,
            failed,
            cache.hits,
            cache.total,
            100 * cache.hit_rate,
            client.requests_made,
            session_seq,
            rotations,
        )

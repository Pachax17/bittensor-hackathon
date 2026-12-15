"""Integration tests for miner apps, validator round, JSONL rescore, and gateway."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import bittensor as bt
import httpx
import pytest

from subnet.gateway import create_gateway_app
from subnet.mercari import MOCK_ANCHOR_TIMESTAMP, MercariClient, build_mercari_url
from subnet.miner import MinerMode, _resolve_external_ip, create_app, register_axon
from subnet.protocol import (
    ItemCondition,
    ListingStatus,
    MercariListing,
    ResaleIntelligenceSynapse,
)
from subnet.rescore import audit_log_file, main as rescore_main
from subnet.validator import (
    MinerTarget,
    append_jsonl_record,
    apply_local_miner_overrides,
    detect_duplicate_submissions,
    discover_miners_from_metagraph,
    parse_args,
    query_miner,
    run_validation_round,
    run_validator,
    submit_weights_onchain,
)


class _MultiAppASGITransport(httpx.AsyncBaseTransport):
    """Route miner base URLs to in-process ASGI apps without opening sockets."""

    def __init__(self, routes: dict[str, httpx.ASGITransport]) -> None:
        self._routes = routes

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        origin = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
        transport = self._routes[origin]
        return await transport.handle_async_request(request)


@pytest.mark.asyncio
async def test_all_miner_modes_health_and_query() -> None:
    """All 4 miner FastAPI apps respond to /health and /query via ASGITransport."""
    synapse = ResaleIntelligenceSynapse(
        query_brand="Comme des Garcons",
        max_results=5,
        reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
    )

    for mode in (MinerMode.HONEST, MinerMode.WEAK, MinerMode.RANDOM, MinerMode.LIAR):
        app = create_app(mode=mode, offline_mode=True)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://miner") as client:
                health_resp = await client.get("/health")
                assert health_resp.status_code == 200
                health_data = health_resp.json()
                assert health_data["status"] == "ok"
                assert health_data["mode"] == mode.value
                assert health_data["offline_mode"] is True

                query_resp = await client.post("/query", json=synapse.model_dump(mode="json"))
                assert query_resp.status_code == 200
                parsed = ResaleIntelligenceSynapse.model_validate(query_resp.json())
                assert len(parsed.listings) >= 1


@pytest.mark.asyncio
async def test_validation_round_and_rescore_zero_mismatches(tmp_path: Path) -> None:
    """Full validation round across 4 miners logs JSONL and rescores with 0 mismatches."""
    miner_specs = [
        ("http://127.0.0.1:8001", MinerMode.HONEST),
        ("http://127.0.0.1:8002", MinerMode.WEAK),
        ("http://127.0.0.1:8003", MinerMode.RANDOM),
        ("http://127.0.0.1:8004", MinerMode.LIAR),
    ]
    apps = {url: create_app(mode=mode, offline_mode=True) for url, mode in miner_specs}
    routes = {url: httpx.ASGITransport(app=app) for url, app in apps.items()}
    router_transport = _MultiAppASGITransport(routes)

    async with (
        MercariClient(offline_mode=True) as mercari_client,
        httpx.AsyncClient(transport=router_transport) as http_client,
    ):
        record = await run_validation_round(
            round_id=0,
            miner_urls=[url for url, _ in miner_specs],
            mercari_client=mercari_client,
            http_client=http_client,
            brand="Comme des Garcons",
            offline_mode=True,
        )

    scores = [m["scoring_result"]["score"] for m in record["miners"]]
    honest_score, weak_score, random_score, liar_score = scores
    assert honest_score > weak_score > 0.0
    assert random_score == 0.0
    assert liar_score == 0.0
    assert sum(record["weights"]) == pytest.approx(1.0)

    log_path = tmp_path / "validator-test.jsonl"
    append_jsonl_record(log_path, record)

    rounds, checked, mismatches = audit_log_file(log_path)
    assert rounds == 1
    assert checked == 4
    assert mismatches == 0
    assert rescore_main([str(log_path)]) == 0


@pytest.mark.asyncio
async def test_per_miner_anti_copycat_challenges_and_rescore(tmp_path: Path) -> None:
    """Multiple miners receive distinct per-miner challenges and rescore with 0 mismatches."""
    miner_specs = [
        ("http://127.0.0.1:8001", MinerMode.HONEST),
        ("http://127.0.0.1:8002", MinerMode.WEAK),
        ("http://127.0.0.1:8003", MinerMode.RANDOM),
        ("http://127.0.0.1:8004", MinerMode.LIAR),
    ]
    apps = {url: create_app(mode=mode, offline_mode=True) for url, mode in miner_specs}
    routes = {url: httpx.ASGITransport(app=app) for url, app in apps.items()}
    router_transport = _MultiAppASGITransport(routes)

    async with (
        MercariClient(offline_mode=True) as mercari_client,
        httpx.AsyncClient(transport=router_transport) as http_client,
    ):
        record = await run_validation_round(
            round_id=0,
            miner_urls=[url for url, _ in miner_specs],
            mercari_client=mercari_client,
            http_client=http_client,
            brand=None,
            offline_mode=True,
            round_seed=42,
        )

        pinned_record = await run_validation_round(
            round_id=1,
            miner_urls=[url for url, _ in miner_specs],
            mercari_client=mercari_client,
            http_client=http_client,
            brand="Comme des Garcons",
            offline_mode=True,
            round_seed=42,
        )

    assert record["round_seed"] == 42
    brands = [m["request_synapse"]["query_brand"] for m in record["miners"]]
    masked_items = [m["request_synapse"]["masked_sold_item"] for m in record["miners"]]
    for miner_entry, ms in zip(record["miners"], masked_items):
        assert ms["title"] is None
        assert ms["listed_timestamp"] is None
        assert isinstance(miner_entry["spot_check_seed"], int)

    miner_tuples = [
        (ms["brand"], ms["category"], ms["condition"], ms["size"]) for ms in masked_items
    ]
    assert len(set(brands)) == 4
    assert len(set(miner_tuples)) == 4

    scores = [m["scoring_result"]["score"] for m in record["miners"]]
    honest_score, weak_score, random_score, liar_score = scores
    assert honest_score > weak_score > 0.0
    assert random_score == 0.0
    assert liar_score == 0.0

    # Pinned brand still assigns distinct masked_sold_items across miners when multiple exist
    pinned_masked = [m["request_synapse"]["masked_sold_item"] for m in pinned_record["miners"]]
    for miner_entry, ms in zip(pinned_record["miners"], pinned_masked):
        assert ms["title"] is None
        assert ms["listed_timestamp"] is None
        assert isinstance(miner_entry["spot_check_seed"], int)

    pinned_tuples = [
        (ms["brand"], ms["category"], ms["condition"], ms["size"]) for ms in pinned_masked
    ]
    pinned_prices = [m["actual_sold_price_jpy"] for m in pinned_record["miners"]]
    assert len(set(pinned_tuples[:2])) == 2
    assert len(set(pinned_prices[:2])) == 2

    log_path = tmp_path / "validator-anticopycat.jsonl"
    append_jsonl_record(log_path, record)
    append_jsonl_record(log_path, pinned_record)

    rounds, checked, mismatches = audit_log_file(log_path)
    assert rounds == 2
    assert checked == 8
    assert mismatches == 0
    assert rescore_main([str(log_path)]) == 0


@pytest.mark.asyncio
async def test_miner_http_auth_with_real_wallets(tmp_path: Path) -> None:
    """Verify Bittensor v11 http_auth: valid=200, missing/tampered/wrong-receiver/replay=401."""
    val_wallet = bt.Wallet(path=str(tmp_path), name="validator", hotkey="val_hk")
    val_wallet.create_new_coldkey(n_words=12, use_password=False, overwrite=True)
    val_wallet.create_new_hotkey(n_words=12, use_password=False, overwrite=True)

    miner_wallet = bt.Wallet(path=str(tmp_path), name="miner", hotkey="miner_hk")
    miner_wallet.create_new_coldkey(n_words=12, use_password=False, overwrite=True)
    miner_wallet.create_new_hotkey(n_words=12, use_password=False, overwrite=True)

    other_wallet = bt.Wallet(path=str(tmp_path), name="other", hotkey="other_hk")
    other_wallet.create_new_coldkey(n_words=12, use_password=False, overwrite=True)
    other_wallet.create_new_hotkey(n_words=12, use_password=False, overwrite=True)

    miner_ss58 = miner_wallet.hotkey.ss58_address
    nonce_store = bt.http_auth.InMemoryNonceStore()
    app = create_app(
        mode=MinerMode.HONEST,
        offline_mode=True,
        require_auth=True,
        self_hotkey_ss58=miner_ss58,
        nonce_store=nonce_store,
    )

    synapse = ResaleIntelligenceSynapse(
        query_brand="Comme des Garcons",
        max_results=3,
        reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
    )
    body_bytes = synapse.model_dump_json().encode("utf-8")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://miner") as client:
            # 1. Valid signed request via query_miner -> 200 OK
            parsed, err = await query_miner(
                client,
                "http://miner",
                synapse,
                wallet=val_wallet,
                receiver_ss58=miner_ss58,
            )
            assert err is None
            assert parsed is not None
            assert len(parsed.listings) >= 1

            # 2. Missing auth headers -> 401
            missing_resp = await client.post(
                "/query",
                content=body_bytes,
                headers={"Content-Type": "application/json"},
            )
            assert missing_resp.status_code == 401

            # 3. Tampered body -> 401
            signed_headers = bt.http_auth.sign(
                val_wallet,
                method="POST",
                path="/query",
                body=body_bytes,
                receiver_ss58=miner_ss58,
            )
            signed_headers["Content-Type"] = "application/json"
            tampered_body = synapse.model_copy(
                update={"query_brand": "Visvim"}
            ).model_dump_json().encode("utf-8")
            tampered_resp = await client.post(
                "/query",
                content=tampered_body,
                headers=signed_headers,
            )
            assert tampered_resp.status_code == 401

            # 4. Wrong receiver -> 401
            wrong_receiver_headers = bt.http_auth.sign(
                val_wallet,
                method="POST",
                path="/query",
                body=body_bytes,
                receiver_ss58=other_wallet.hotkey.ss58_address,
            )
            wrong_receiver_headers["Content-Type"] = "application/json"
            wrong_rx_resp = await client.post(
                "/query",
                content=body_bytes,
                headers=wrong_receiver_headers,
            )
            assert wrong_rx_resp.status_code == 401

            # 5. Replay protection: first valid request succeeds (200), exact replay fails (401)
            replay_headers = bt.http_auth.sign(
                val_wallet,
                method="POST",
                path="/query",
                body=body_bytes,
                receiver_ss58=miner_ss58,
            )
            replay_headers["Content-Type"] = "application/json"
            first_resp = await client.post("/query", content=body_bytes, headers=replay_headers)
            assert first_resp.status_code == 200
            second_resp = await client.post("/query", content=body_bytes, headers=replay_headers)
            assert second_resp.status_code == 401


@pytest.mark.asyncio
async def test_gateway_endpoints() -> None:
    """Gateway /health, /resale/search, and /resale/estimate work via ASGITransport."""
    app = create_gateway_app(miner_urls=[], offline_mode=True)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            search = await client.post(
                "/resale/search",
                json={"brand": "Comme des Garcons", "limit": 5},
            )
            assert search.status_code == 200
            search_data = search.json()
            assert search_data["source"] in (
                "mercari_offline",
                "neon_production",
                "cohort_store",
            )
            assert search_data["metrics"]["total_listings"] >= 1
            assert len(search_data["listings"]) >= 1

            estimate = await client.post(
                "/resale/estimate",
                json={
                    "title": "Comme des Garcons Homme Plus Jacket",
                    "brand": "Comme des Garcons",
                    "category": "Outerwear",
                    "condition": ItemCondition.GOOD.value,
                },
            )
            assert estimate.status_code == 200
            est_data = estimate.json()
            assert est_data["predicted_price_jpy"] > 0
            assert 0.0 <= est_data["confidence"] <= 1.0
            assert est_data["comparable_count"] >= 1


@pytest.mark.asyncio
async def test_gateway_dashboard_and_audit_endpoint(tmp_path: Path) -> None:
    """Gateway GET / returns HTML console and GET /audit/latest audits validator JSONL."""
    app = create_gateway_app(miner_urls=[], offline_mode=True, log_dirs=[tmp_path])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
            dash_resp = await client.get("/")
            assert dash_resp.status_code == 200
            assert "text/html" in dash_resp.headers["content-type"]
            assert "Mekke" in dash_resp.text

            empty_audit = await client.get("/audit/latest")
            assert empty_audit.status_code == 200
            empty_data = empty_audit.json()
            assert empty_data["found"] is False
            assert empty_data["mismatches"] == 0

            miner_specs = [
                ("http://127.0.0.1:8001", MinerMode.HONEST),
                ("http://127.0.0.1:8002", MinerMode.WEAK),
                ("http://127.0.0.1:8003", MinerMode.RANDOM),
                ("http://127.0.0.1:8004", MinerMode.LIAR),
            ]
            apps = {url: create_app(mode=mode, offline_mode=True) for url, mode in miner_specs}
            routes = {url: httpx.ASGITransport(app=m_app) for url, m_app in apps.items()}
            router_transport = _MultiAppASGITransport(routes)
            async with (
                MercariClient(offline_mode=True) as mercari_client,
                httpx.AsyncClient(transport=router_transport) as http_client,
            ):
                record = await run_validation_round(
                    round_id=0,
                    miner_urls=[url for url, _ in miner_specs],
                    mercari_client=mercari_client,
                    http_client=http_client,
                    brand="Comme des Garcons",
                    offline_mode=True,
                )
            log_path = tmp_path / "validator-dashboard.jsonl"
            append_jsonl_record(log_path, record)

            audit_resp = await client.get("/audit/latest")
            assert audit_resp.status_code == 200
            audit_data = audit_resp.json()
            assert audit_data["found"] is True
            assert audit_data["rounds"] == 1
            assert audit_data["miner_evals"] == 4
            assert audit_data["mismatches"] == 0
            latest_round = audit_data["latest_round"]
            assert latest_round["round_index"] == 0
            assert len(latest_round["miners"]) == 4
            for miner_entry in latest_round["miners"]:
                for key in (
                    "url",
                    "query_brand",
                    "score",
                    "task1_score",
                    "task2_score",
                    "passed_gates",
                    "gate_failure_reason",
                    "latency_ms",
                    "collusion_flagged",
                ):
                    assert key in miner_entry


@pytest.mark.asyncio
async def test_multi_round_ema_smoothing_and_rescore(tmp_path: Path) -> None:
    """Multi-round EMA smoothing updates weights deterministically and rescores with 0 mismatches."""
    miner_specs = [
        ("http://127.0.0.1:8001", MinerMode.HONEST),
        ("http://127.0.0.1:8002", MinerMode.WEAK),
        ("http://127.0.0.1:8003", MinerMode.RANDOM),
        ("http://127.0.0.1:8004", MinerMode.LIAR),
    ]
    apps = {url: create_app(mode=mode, offline_mode=True) for url, mode in miner_specs}
    routes = {url: httpx.ASGITransport(app=app) for url, app in apps.items()}
    router_transport = _MultiAppASGITransport(routes)
    miner_urls = [url for url, _ in miner_specs]
    ema_state: dict[str, float] = {}

    async with (
        MercariClient(offline_mode=True) as mercari_client,
        httpx.AsyncClient(transport=router_transport) as http_client,
    ):
        r0 = await run_validation_round(
            round_id=0,
            miner_urls=miner_urls,
            mercari_client=mercari_client,
            http_client=http_client,
            brand="Comme des Garcons",
            offline_mode=True,
            round_seed=10,
            ema_state=ema_state,
            ema_alpha=0.3,
        )
        r1 = await run_validation_round(
            round_id=1,
            miner_urls=miner_urls,
            mercari_client=mercari_client,
            http_client=http_client,
            brand="Visvim",
            offline_mode=True,
            round_seed=20,
            ema_state=ema_state,
            ema_alpha=0.3,
        )

    assert r0["ema_alpha"] == 0.3
    assert r0["ema_scores_before"] == {}
    assert sum(r0["weights"]) == pytest.approx(1.0)
    assert sum(r1["weights"]) == pytest.approx(1.0)

    # Round 0 initializes EMA to raw score; Round 1 blends 0.3 * raw + 0.7 * prev
    for entry0, entry1 in zip(r0["miners"], r1["miners"]):
        url = entry0["miner_url"]
        s0 = entry0["scoring_result"]["score"]
        s1 = entry1["scoring_result"]["score"]
        assert r0["ema_scores_after"][url] == round(s0, 6)
        assert r1["ema_scores_before"][url] == round(s0, 6)
        assert r1["ema_scores_after"][url] == round(0.3 * s1 + 0.7 * round(s0, 6), 6)
        assert entry0["latency_ms"] >= 0.0
        assert entry1["latency_ms"] >= 0.0
        assert isinstance(entry0["collusion_flagged"], bool)

    # Verify Sybil duplicate-submission detector flags identical same-brand item_ids
    dup_flagged = detect_duplicate_submissions(
        [
            {
                "uid": 0,
                "request_synapse": {"query_brand": "Visvim"},
                "response_synapse": {"listings": [{"item_id": "m1"}, {"item_id": "m2"}]},
            },
            {
                "uid": 1,
                "request_synapse": {"query_brand": "Visvim"},
                "response_synapse": {"listings": [{"item_id": "m1"}, {"item_id": "m2"}]},
            },
            {
                "uid": 2,
                "request_synapse": {"query_brand": "Visvim"},
                "response_synapse": {"listings": [{"item_id": "m3"}]},
            },
        ]
    )
    assert dup_flagged == {0, 1}

    log_path = tmp_path / "validator-ema.jsonl"
    append_jsonl_record(log_path, r0)
    append_jsonl_record(log_path, r1)

    rounds, checked, mismatches = audit_log_file(log_path)
    assert rounds == 2
    assert checked == 8
    assert mismatches == 0
    assert rescore_main([str(log_path)]) == 0


def test_discover_miners_from_metagraph_and_submit_weights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Metagraph discovery includes served axons even when active=False past activity_cutoff."""

    def _neuron(uid: int, hotkey: str, active: bool, axon: str | None) -> bt.MetagraphNeuron:
        return bt.MetagraphNeuron(
            uid=uid,
            hotkey=hotkey,
            coldkey="ck",
            active=active,
            validator_permit=False,
            last_update=0,
            block_at_registration=0,
            rank=0.0,
            trust=0.0,
            consensus=0.0,
            incentive=0.0,
            dividends=0.0,
            pruning_score=0.0,
            emission=bt.Balance(0),
            alpha_stake=bt.Balance(0),
            tao_stake=bt.Balance(0),
            total_stake=bt.Balance(0),
            axon=axon,
            identity=None,
            commitment=None,
        )

    metagraph = bt.Metagraph(
        netuid=1,
        mechid=0,
        name="mekke",
        symbol="TAO",
        block=100,
        tempo=360,
        last_step=90,
        blocks_since_last_step=10,
        owner_hotkey="owner_hk",
        owner_coldkey="owner_ck",
        network_registered_at=1,
        num_uids=5,
        max_uids=256,
        price=None,
        moving_price=None,
        identity=None,
        neurons=[
            _neuron(0, "validator_hk", True, "127.0.0.1:9000"),
            _neuron(1, "miner_hk_1", True, "127.0.0.1:8001"),
            _neuron(2, "miner_hk_2", False, "127.0.0.1:8002"),
            _neuron(3, "miner_hk_3", True, "0.0.0.0:0"),
            _neuron(4, "miner_hk_4", True, "https://miner4.example.com:8443"),
            _neuron(5, "miner_hk_5", False, None),
        ],
        commitments={},
        unregistered_commitments={},
        raw={},
    )

    mock_subtensor = MagicMock()
    mock_subtensor.execute.return_value = MagicMock(success=True)
    mock_wallet = MagicMock()

    monkeypatch.setattr(bt.metagraph, "fetch", lambda subtensor, netuid: metagraph)

    targets = discover_miners_from_metagraph(
        mock_subtensor,
        netuid=1,
        exclude_hotkey="validator_hk",
    )
    assert targets == [
        MinerTarget(uid=1, hotkey="miner_hk_1", url="http://127.0.0.1:8001"),
        MinerTarget(uid=2, hotkey="miner_hk_2", url="http://127.0.0.1:8002"),
        MinerTarget(uid=4, hotkey="miner_hk_4", url="https://miner4.example.com:8443"),
    ]

    receipt = submit_weights_onchain(
        uids=[t.uid for t in targets],
        weights=[0.5, 0.3, 0.2],
        netuid=1,
        wallet=mock_wallet,
        subtensor=mock_subtensor,
    )
    assert receipt.success is True
    mock_subtensor.execute.assert_called_once()
    called_intent, called_kwargs = (
        mock_subtensor.execute.call_args.args[0],
        mock_subtensor.execute.call_args.kwargs,
    )
    assert isinstance(called_intent, bt.SetWeights)
    assert called_intent.netuid == 1
    assert called_intent.uids == [1, 2, 4]
    assert called_intent.weights == [0.5, 0.3, 0.2]
    assert called_kwargs["wallet"] is mock_wallet


@pytest.mark.asyncio
async def test_run_validator_rejects_onchain_without_live(tmp_path: Path) -> None:
    """Passing --onchain without --live refuses to publish weights from offline data."""
    for argv in (
        ["--onchain", "--once", "--log-dir", str(tmp_path)],
        ["--onchain", "--offline", "--once", "--log-dir", str(tmp_path)],
    ):
        args = parse_args(argv)
        with pytest.raises(ValueError, match="offline mode"):
            await run_validator(args)


@pytest.mark.asyncio
async def test_live_validation_round_refuses_mock_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live validation round raises RuntimeError when search yields no SOLD items."""
    on_sale_only = [
        MercariListing(
            item_id="m70000000001",
            url=build_mercari_url("m70000000001"),
            title="COMME des GARCONS Live On Sale Item",
            brand="Comme des Garcons",
            category="Outerwear",
            condition=ItemCondition.GOOD,
            price_jpy=25000,
            status=ListingStatus.ON_SALE,
            created_timestamp=MOCK_ANCHOR_TIMESTAMP - 600,
        )
    ]

    async def _search_with_status(
        brand: str,
        category: str | None = None,
        limit: int = 10,
        status: ListingStatus | None = None,
    ) -> list[MercariListing]:
        return [] if status == ListingStatus.SOLD else on_sale_only

    async def _search_without_status(
        brand: str,
        category: str | None = None,
        limit: int = 10,
    ) -> list[MercariListing]:
        return on_sale_only

    def _forbid_mock_fallback(*args: object, **kwargs: object) -> list[MercariListing]:
        raise AssertionError("get_mock_sold_listings must not be called in --live mode")

    async with (
        MercariClient(offline_mode=False) as mercari_client,
        httpx.AsyncClient() as http_client,
    ):
        monkeypatch.setattr(mercari_client, "get_mock_sold_listings", _forbid_mock_fallback)

        for search_fn in (_search_with_status, _search_without_status):
            monkeypatch.setattr(mercari_client, "search", search_fn)
            with pytest.raises(RuntimeError, match="refusing to fall back to mock catalog"):
                await run_validation_round(
                    round_id=0,
                    miner_urls=["http://127.0.0.1:8001"],
                    mercari_client=mercari_client,
                    http_client=http_client,
                    brand="Comme des Garcons",
                    offline_mode=False,
                )


# ---------------------------------------------------------------------------
# V2 72h Commit-Reveal + Beat-the-Baseline runtime tests
# ---------------------------------------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402
import json  # noqa: E402

import subnet.miner as miner_module  # noqa: E402
from subnet.baseline import PublicBaseline  # noqa: E402
from subnet.cohort_store import (  # noqa: E402
    CohortStore,
    verify_challenge_signature,
    verify_outcome_signature,
)
from subnet.mercari import SpotCheckResult  # noqa: E402
from subnet.protocol import (  # noqa: E402
    ForecastChallenge,
    ForecastCommitRequest,
    ForecastCommitResponse,
    ForecastItem,
    ForecastRevealRequest,
    ForecastRevealResponse,
    compute_commitment_hash,
    compute_outcome_snapshot_hash,
)
from subnet.scoring import ForecastScoringConfig  # noqa: E402
from subnet.validator import (  # noqa: E402
    _select_miner_targets,
    build_forecast_challenge,
    run_forecast_round,
)

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_V2_CONDITIONS = ["new", "good", "poor", "like_new", "fair"]


def _seed_v2_store(db_path: Path, n: int = 100) -> CohortStore:
    """Hermetic neon_production-tagged chronological history (condition drives sell-through)."""
    store = CohortStore(db_path=db_path)
    start = datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(n):
        condition = _V2_CONDITIONS[i % len(_V2_CONDITIONS)]
        sold = condition in {"new", "like_new"}
        listed = 10000 + (i % 7) * 1000
        first_seen = start + timedelta(hours=6 * i)
        rows.append(
            {
                "source_item_id": f"m5{i:010d}",
                "brand": "Needles" if i % 2 == 0 else "Visvim",
                "category": "Bottoms",
                "title": f"Seeded runtime item {i}",
                "condition": condition,
                "size": "M",
                "listed_price_jpy": listed,
                "sold_within_72h": sold,
                "clearing_price_jpy": int(round(listed * 0.9)) if sold else listed,
                "first_seen_at": first_seen.isoformat(),
                "resolved_at": (first_seen + timedelta(hours=72)).isoformat(),
                "data_origin": "neon_production",
            }
        )
    assert store.upsert_historical_records(rows) == n
    return store


def _make_wallet(tmp_path: Path, name: str) -> bt.Wallet:
    wallet = bt.Wallet(path=str(tmp_path), name=name, hotkey=f"{name}_hk")
    wallet.create_new_coldkey(n_words=12, use_password=False, overwrite=True)
    wallet.create_new_hotkey(n_words=12, use_password=False, overwrite=True)
    return wallet


def _sampled_challenge(
    store: CohortStore,
    cohort_id: str = "runtime-v2-cohort",
    size: int = 12,
    wallet: bt.Wallet | None = None,
) -> ForecastChallenge:
    raw_items, _, origin = store.sample_resolved_backtest_cohort(cohort_id, size=size, seed=9)
    return build_forecast_challenge(
        cohort_id=cohort_id,
        items=[ForecastItem.model_validate(raw) for raw in raw_items],
        created_at=MOCK_ANCHOR_TIMESTAMP,
        data_origin=origin,
        wallet=wallet,
    )


class _YieldingMultiAppASGITransport(_MultiAppASGITransport):
    """Simulate realistic network I/O yield on cross-miner /predict HTTP calls."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        import asyncio

        await asyncio.sleep(0.002)
        return await super().handle_async_request(request)


class _MinerHttpxProxy:
    """Replace httpx inside subnet.miner so copycat /predict probes hit in-process ASGI apps."""

    def __init__(self, routes: dict[str, httpx.ASGITransport]) -> None:
        self._routes = routes

    def AsyncClient(self, *args: object, **kwargs: object) -> httpx.AsyncClient:  # noqa: N802
        return _REAL_ASYNC_CLIENT(transport=_YieldingMultiAppASGITransport(self._routes))

    def __getattr__(self, name: str) -> object:
        return getattr(httpx, name)


@pytest.mark.asyncio
async def test_v2_miner_commit_reveal_predict_across_all_modes(tmp_path: Path) -> None:
    """POST /commit + /reveal + /predict on honest/baseline/copycat/liar FastAPI miner apps."""
    db_path = tmp_path / "cohorts.db"
    store = _seed_v2_store(db_path)
    baseline = PublicBaseline.fit_from_records(store.load_chronological_split(split="train"))
    val_wallet = _make_wallet(tmp_path, "validator")
    challenge = _sampled_challenge(store, wallet=val_wallet)
    assert challenge.validator_signature and verify_challenge_signature(challenge)
    item_ids = {item.item_id for item in challenge.items}

    for mode in (MinerMode.HONEST, MinerMode.BASELINE, MinerMode.COPYCAT, MinerMode.LIAR):
        hotkey = f"miner-{mode.value}-9000"
        app = create_app(
            mode=mode,
            offline_mode=True,
            baseline=baseline,
            miner_hotkey=hotkey,
            db_path=db_path,
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://miner") as client:
                commit_req = ForecastCommitRequest(challenge=challenge, miner_hotkey=hotkey)
                commit_resp = await client.post(
                    "/commit", json=commit_req.model_dump(mode="json")
                )
                assert commit_resp.status_code == 200, commit_resp.text
                commit = ForecastCommitResponse.model_validate(commit_resp.json())
                assert commit.cohort_id == challenge.cohort_id
                assert commit.miner_hotkey == hotkey
                assert len(commit.commitment_hash) == 64

                reveal_req = ForecastRevealRequest(
                    cohort_id=challenge.cohort_id,
                    commitment_hash=commit.commitment_hash,
                    snapshot_hash=challenge.snapshot_hash,
                )
                reveal_resp = await client.post(
                    "/reveal", json=reveal_req.model_dump(mode="json")
                )
                assert reveal_resp.status_code == 200, reveal_resp.text
                reveal = ForecastRevealResponse.model_validate(reveal_resp.json())
                assert {f.item_id for f in reveal.forecasts} == item_ids
                recomputed = compute_commitment_hash(
                    challenge.cohort_id, reveal.miner_hotkey, reveal.salt, reveal.forecasts
                )
                if mode == MinerMode.LIAR:
                    assert recomputed != commit.commitment_hash
                else:
                    assert recomputed == commit.commitment_hash

                if mode == MinerMode.BASELINE:
                    by_id = {f.item_id: f for f in reveal.forecasts}
                    for item in challenge.items:
                        est = baseline.predict_item(
                            item.brand, item.category, listed_price_jpy=item.listed_price_jpy
                        )
                        assert by_id[item.item_id].sale_prob_72h == pytest.approx(
                            est.sale_prob_72h, abs=1e-6
                        )
                        assert by_id[item.item_id].predicted_price_jpy == est.expected_price_jpy

                sample = challenge.items[0]
                predict = await client.post(
                    "/predict",
                    json={
                        "item_id": sample.item_id,
                        "title": sample.title,
                        "brand": sample.brand,
                        "category": sample.category,
                        "condition": sample.condition.value,
                        "size": sample.size,
                        "listed_price_jpy": sample.listed_price_jpy,
                    },
                )
                assert predict.status_code == 200, predict.text
                pred = predict.json()
                for key in (
                    "fair_price_jpy",
                    "predicted_price_jpy",
                    "sale_prob_72h",
                    "sells_fast",
                    "baseline_sale_prob_72h",
                    "baseline_price_jpy",
                ):
                    assert key in pred
                assert pred["fair_price_jpy"] > 0
                assert 0.0 <= pred["sale_prob_72h"] <= 1.0
                assert isinstance(pred["sells_fast"], bool)

                # Protocol guards: unknown cohort reveal, tampered snapshot, forged signature.
                missing = await client.post(
                    "/reveal", json={"cohort_id": "never-committed"}
                )
                assert missing.status_code == 404

                bad_snapshot = challenge.model_copy(update={"snapshot_hash": "0" * 64})
                bad_snap_resp = await client.post(
                    "/commit",
                    json=ForecastCommitRequest(challenge=bad_snapshot).model_dump(mode="json"),
                )
                assert bad_snap_resp.status_code == 400

                forged = challenge.model_copy(update={"validator_signature": "ab" * 64})
                forged_resp = await client.post(
                    "/commit",
                    json=ForecastCommitRequest(challenge=forged).model_dump(mode="json"),
                )
                assert forged_resp.status_code == 401


@pytest.mark.asyncio
async def test_v2_run_forecast_round_signed_challenge_hotkey_ema_and_rescore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2 signed commit-reveal rounds: identical challenge, hotkey-keyed EMA, 0 rescore mismatches."""
    db_path = tmp_path / "cohorts.db"
    store = _seed_v2_store(db_path)
    baseline = PublicBaseline.fit_from_records(store.load_chronological_split(split="train"))
    val_wallet = _make_wallet(tmp_path, "validator")

    modes = [MinerMode.HONEST, MinerMode.BASELINE, MinerMode.COPYCAT, MinerMode.LIAR]
    urls = [f"http://127.0.0.1:{8101 + idx}" for idx in range(len(modes))]
    wallets = {mode: _make_wallet(tmp_path, f"miner{mode.value}") for mode in modes}
    hotkeys = {mode: wallets[mode].hotkey.ss58_address for mode in modes}
    miner_hotkeys = {url: hotkeys[mode] for url, mode in zip(urls, modes)}

    apps = {
        url: create_app(
            mode=mode,
            offline_mode=True,
            baseline=baseline,
            miner_hotkey=hotkeys[mode],
            db_path=db_path,
            copy_from_url=urls[0] if mode == MinerMode.COPYCAT else None,
        )
        for url, mode in zip(urls, modes)
    }
    routes = {url: httpx.ASGITransport(app=app) for url, app in apps.items()}
    monkeypatch.setattr(miner_module, "httpx", _MinerHttpxProxy(routes))

    ema_state: dict[str, float] = {}
    records = []
    async with httpx.AsyncClient(transport=_MultiAppASGITransport(routes)) as http_client:
        for round_id, seed in enumerate((101, 202)):
            records.append(
                await run_forecast_round(
                    round_id=round_id,
                    miner_urls=urls,
                    http_client=http_client,
                    cohort_store=store,
                    baseline=baseline,
                    cohort_size=12,
                    backtest_cohort=True,
                    round_seed=seed,
                    wallet=val_wallet,
                    miner_hotkeys=miner_hotkeys,
                    ema_state=ema_state,
                    ema_alpha=0.3,
                )
            )

    r0, r1 = records
    expected_hotkeys = [hotkeys[mode] for mode in modes]
    for rec in records:
        assert rec["schema_version"] == "forecast_v2"
        assert rec["data_origin"] == "neon_production"
        assert rec["miner_hotkeys"] == expected_hotkeys
        assert rec["challenge"]["validator_hotkey"] == val_wallet.hotkey.ss58_address
        signed = ForecastChallenge.model_validate(rec["challenge"])
        assert verify_challenge_signature(signed) is True
        assert sum(rec["weights"]) == pytest.approx(1.0) or sum(rec["weights"]) == 0.0

        # Every miner committed to the exact same signed cohort (same snapshot_hash/items).
        item_ids = {item["item_id"] for item in rec["challenge"]["items"]}
        for entry in rec["miners"]:
            assert entry["commit_error"] is None and entry["reveal_error"] is None
            assert {f["item_id"] for f in entry["submission"]["forecasts"]} == item_ids
    for app in apps.values():
        committed_cohorts = {cohort for cohort, _ in app.state.commitments}
        assert committed_cohorts == {r0["challenge"]["cohort_id"], r1["challenge"]["cohort_id"]}
    assert r0["challenge"]["snapshot_hash"] != r1["challenge"]["snapshot_hash"]

    # Adversaries earn exactly 0.0 with the specific gate; honest is never zeroed by a gate.
    for rec in records:
        results = rec["scoring_results"]
        honest_res = results[hotkeys[MinerMode.HONEST]]
        assert honest_res["passed_gates"] is True
        assert results[hotkeys[MinerMode.BASELINE]]["score"] == 0.0
        assert (
            results[hotkeys[MinerMode.BASELINE]]["gate_failure_reason"]
            == "below_or_equal_public_baseline"
        )
        assert results[hotkeys[MinerMode.COPYCAT]]["score"] == 0.0
        assert (
            results[hotkeys[MinerMode.COPYCAT]]["gate_failure_reason"]
            == "duplicate_commitment_copy"
        )
        assert results[hotkeys[MinerMode.LIAR]]["score"] == 0.0
        assert (
            results[hotkeys[MinerMode.LIAR]]["gate_failure_reason"] == "invalid_commitment_hash"
        )

    # Hotkey-keyed EMA: round 0 initializes at raw score, round 1 blends 0.3 * raw + 0.7 * prev.
    assert r0["ema_alpha"] == 0.3
    assert r0["ema_scores_before"] == {}
    assert set(r0["ema_scores_after"]) == set(expected_hotkeys)
    for hk in expected_hotkeys:
        s0 = r0["scoring_results"][hk]["score"]
        s1 = r1["scoring_results"][hk]["score"]
        assert r0["ema_scores_after"][hk] == round(s0, 6)
        assert r1["ema_scores_before"][hk] == round(s0, 6)
        assert r1["ema_scores_after"][hk] == round(0.3 * s1 + 0.7 * round(s0, 6), 6)
    assert ema_state == r1["ema_scores_after"]

    log_path = tmp_path / "validator-v2.jsonl"
    for rec in records:
        append_jsonl_record(log_path, rec)
    rounds, checked, mismatches = audit_log_file(log_path)
    assert (rounds, checked, mismatches) == (2, 8, 0)
    assert rescore_main([str(log_path)]) == 0

    # Deterministic replay must catch a tampered log (score inflated for the liar).
    tampered = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
    liar_entry = next(m for m in tampered["miners"] if m["miner_hotkey"] == hotkeys[MinerMode.LIAR])
    liar_entry["scoring_result"]["score"] = 0.9
    tampered_path = tmp_path / "validator-v2-tampered.jsonl"
    tampered_path.write_text(json.dumps(tampered) + "\n", encoding="utf-8")
    assert audit_log_file(tampered_path)[2] > 0


@pytest.mark.asyncio
async def test_v2_gateway_predict_baseline_stats_audit_and_dashboard(tmp_path: Path) -> None:
    """Gateway V2: /resale/predict, /baseline/stats, /audit/run, /audit/latest and dashboard."""
    db_path = tmp_path / "cohorts.db"
    store = _seed_v2_store(db_path)
    baseline = PublicBaseline.fit_from_records(
        store.load_chronological_split(split="train"), source="neon_production"
    )
    baseline_path = tmp_path / "public_baseline.json"
    baseline.save_json(baseline_path)
    log_dir = tmp_path / "logs"

    app = create_gateway_app(
        miner_urls=[],
        offline_mode=True,
        log_dirs=[log_dir],
        db_path=db_path,
        baseline_path=baseline_path,
    )
    payload = {
        "title": "Needles Track Pants",
        "brand": "Needles",
        "category": "Bottoms",
        "condition": ItemCondition.GOOD.value,
        "listed_price_jpy": 12000,
    }
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
            predict = await client.post("/resale/predict", json=payload)
            assert predict.status_code == 200, predict.text
            pred = predict.json()
            assert pred["fair_price_jpy"] > 0
            assert pred["predicted_price_jpy"] == pred["fair_price_jpy"]
            assert 0.0 <= pred["sale_prob_72h"] <= 1.0
            assert pred["sells_fast"] is (pred["sale_prob_72h"] >= 0.45)
            assert 0.0 < pred["baseline_sale_prob_72h"] < 1.0
            assert pred["baseline_price_jpy"] > 0
            assert pred["data_origin"] == "neon_production"

            estimate = await client.post("/resale/estimate", json=payload)
            assert estimate.status_code == 200
            assert estimate.json()["fair_price_jpy"] == pred["fair_price_jpy"]
            assert estimate.json()["sale_prob_72h"] == pred["sale_prob_72h"]

            stats = await client.get("/baseline/stats")
            assert stats.status_code == 200
            stats_data = stats.json()
            assert stats_data["baseline_source"] == "neon_production"
            assert stats_data["data_origin"] == "neon_production"
            assert stats_data["total_records"] == 80
            assert stats_data["history"]["total_historical_records"] == 100
            assert stats_data["history"]["neon_production_items"] == 100
            assert stats_data["history"]["synthetic_items"] == 0
            assert {b["brand"] for b in stats_data["top_brands"]} == {"Needles", "Visvim"}
            lowered = stats.text.lower()
            assert "postgres" not in lowered and "password" not in lowered

            before = await client.get("/audit/latest")
            assert before.json()["found"] is False

            run = await client.post("/audit/run")
            assert run.status_code == 200, run.text
            run_data = run.json()
            assert run_data["found"] is True
            assert run_data["schema_version"] == "forecast_v2"
            assert run_data["data_origin"] == "neon_production"
            assert run_data["rounds"] == 1
            assert run_data["miner_evals"] == 5
            assert run_data["mismatches"] == 0
            miners = {m["mode"]: m for m in run_data["latest_round"]["miners"]}
            assert set(miners) == {"honest", "tabular", "baseline", "jitter_copycat", "liar"}
            assert miners["baseline"]["score"] == 0.0
            assert miners["baseline"]["gate_failure_reason"] == "below_or_equal_public_baseline"
            assert miners["jitter_copycat"]["score"] == 0.0
            assert miners["jitter_copycat"]["gate_failure_reason"] == "near_duplicate_copy"
            assert miners["liar"]["score"] == 0.0
            assert miners["liar"]["gate_failure_reason"] == "invalid_commitment_hash"
            assert miners["honest"]["passed_gates"] is True
            assert miners["honest"]["score"] > 0.0
            assert miners["tabular"]["passed_gates"] is True
            assert miners["tabular"]["score"] > 0.0
            for key in ("brier_skill", "price_skill", "beat_baseline", "miner_hotkey"):
                assert key in miners["honest"]

            latest = await client.get("/audit/latest")
            latest_data = latest.json()
            assert latest_data["found"] is True
            assert latest_data["schema_version"] == "forecast_v2"
            assert latest_data["mismatches"] == 0
            assert latest_data["latest_round"]["cohort_size"] == 20

            dashboard = await client.get("/")
            assert dashboard.status_code == 200
            assert "Prix juste" in dashboard.text
            assert "Part vite" in dashboard.text
            assert "NetUID 722" in dashboard.text


def test_validator_parse_args_v2_round_seed() -> None:
    """Validator CLI parses --v2, optional --round-seed, and explicit --miners flag."""
    default_args = parse_args(["--v2"])
    assert default_args.v2 is True
    assert default_args.round_seed is None
    assert default_args.explicit_miners is False

    seeded_args = parse_args(["--v2", "--round-seed", "42", "--miners", "http://127.0.0.1:8001"])
    assert seeded_args.v2 is True
    assert seeded_args.round_seed == 42
    assert seeded_args.explicit_miners is True


def test_register_axon_executes_serve_axon_and_resolves_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """register_axon uses subtensor.execute(bt.ServeAxon(...)) and handles ServingRateLimit cleanly."""
    assert _resolve_external_ip("203.0.113.5", "127.0.0.1") == "203.0.113.5"
    assert _resolve_external_ip(None, "203.0.113.8") == "203.0.113.8"

    mock_subtensor = MagicMock()
    mock_subtensor.execute.return_value = MagicMock(success=True, extrinsic_id="8662500-1")
    mock_wallet = MagicMock()
    mock_wallet.hotkey.ss58_address = "5MinerHK"

    receipt = register_axon(
        wallet=mock_wallet,
        netuid=722,
        network="test",
        ip="203.0.113.10",
        port=8001,
        subtensor=mock_subtensor,
    )
    assert receipt.success is True
    mock_subtensor.execute.assert_called_once()
    called_intent = mock_subtensor.execute.call_args.args[0]
    assert isinstance(called_intent, bt.ServeAxon)
    assert called_intent.netuid == 722
    assert called_intent.ip == "203.0.113.10"
    assert called_intent.port == 8001
    assert mock_subtensor.execute.call_args.kwargs["wallet"] is mock_wallet

    failing_subtensor = MagicMock()
    failing_subtensor.execute.return_value = MagicMock(success=False, spec=["success"])
    with pytest.raises(RuntimeError, match="ServeAxon failed"):
        register_axon(
            wallet=mock_wallet,
            netuid=722,
            network="test",
            ip="203.0.113.10",
            port=8001,
            subtensor=failing_subtensor,
        )

    rate_limited_receipt = MagicMock(
        success=False,
        message="",
        error=RuntimeError("An axon or prometheus serving exceeded the rate limit for a registered neuron."),
    )
    rate_limited_subtensor = MagicMock()
    rate_limited_subtensor.execute.return_value = rate_limited_receipt
    matching_mg = MagicMock(
        neurons=[MagicMock(hotkey="5MinerHK", axon="203.0.113.10:8001")]
    )
    monkeypatch.setattr(bt.metagraph, "fetch", lambda subtensor, netuid: matching_mg)
    ok_receipt = register_axon(
        wallet=mock_wallet,
        netuid=722,
        network="test",
        ip="203.0.113.10",
        port=8001,
        subtensor=rate_limited_subtensor,
    )
    assert ok_receipt is rate_limited_receipt


def test_discover_metagraph_async_fetch_and_local_nat_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """discover_miners_from_metagraph awaits bittensor v11 async fetch and overrides ports locally."""
    import asyncio

    def _neuron(uid: int, hotkey: str, active: bool, axon: str | None) -> bt.MetagraphNeuron:
        return bt.MetagraphNeuron(
            uid=uid,
            hotkey=hotkey,
            coldkey="ck",
            active=active,
            validator_permit=False,
            last_update=0,
            block_at_registration=0,
            rank=0.0,
            trust=0.0,
            consensus=0.0,
            incentive=0.0,
            dividends=0.0,
            pruning_score=0.0,
            emission=bt.Balance(0),
            alpha_stake=bt.Balance(0),
            tao_stake=bt.Balance(0),
            total_stake=bt.Balance(0),
            axon=axon,
            identity=None,
            commitment=None,
        )

    metagraph = bt.Metagraph(
        netuid=722,
        mechid=0,
        name="mekke",
        symbol="TAO",
        block=8662500,
        tempo=360,
        last_step=8662400,
        blocks_since_last_step=100,
        owner_hotkey="val_hk",
        owner_coldkey="val_ck",
        network_registered_at=8661469,
        num_uids=2,
        max_uids=256,
        price=None,
        moving_price=None,
        identity=None,
        neurons=[
            _neuron(0, "val_hk", True, None),
            _neuron(1, "miner_hk", True, "203.0.113.10:8001"),
        ],
        commitments={},
        unregistered_commitments={},
        raw={},
    )

    async def _async_fetch(client: object, netuid: int) -> bt.Metagraph:
        assert client == "fake_client"
        assert netuid == 722
        return metagraph

    class _SyncFacade:
        _client = "fake_client"

        def _call(self, coro: object) -> bt.Metagraph:
            return asyncio.run(coro)  # type: ignore[arg-type]

    monkeypatch.setattr(bt.metagraph, "fetch", _async_fetch)
    targets = discover_miners_from_metagraph(_SyncFacade(), netuid=722, exclude_hotkey="val_hk")
    assert targets == [MinerTarget(uid=1, hotkey="miner_hk", url="http://203.0.113.10:8001")]

    overridden = apply_local_miner_overrides(targets, ["http://127.0.0.1:8001"])
    assert overridden == [MinerTarget(uid=1, hotkey="miner_hk", url="http://127.0.0.1:8001")]


@pytest.mark.asyncio
async def test_submit_weights_onchain_failure_and_v2_rescore_with_receipt(
    tmp_path: Path,
) -> None:
    """submit_weights_onchain fails loudly on error and onchain_set_weights preserves 0 mismatches."""
    failing_subtensor = MagicMock()
    failing_subtensor.execute.return_value = MagicMock(success=False, spec=["success"])
    with pytest.raises(RuntimeError, match="SetWeights failed"):
        submit_weights_onchain(
            uids=[1],
            weights=[1.0],
            netuid=722,
            wallet=MagicMock(),
            subtensor=failing_subtensor,
        )

    db_path = tmp_path / "cohorts.db"
    store = _seed_v2_store(db_path)
    baseline = PublicBaseline.fit_from_records(
        store.load_chronological_split(split="train"), source="neon_production"
    )
    baseline_path = tmp_path / "public_baseline.json"
    baseline.save_json(baseline_path)

    empty_db = tmp_path / "empty_miner.db"
    apps = {
        "http://127.0.0.1:8001": create_app(
            mode=MinerMode.HONEST,
            offline_mode=True,
            miner_hotkey="5HonestHK",
            baseline_path=baseline_path,
            db_path=db_path,
        ),
        "http://127.0.0.1:8002": create_app(
            mode=MinerMode.BASELINE,
            offline_mode=True,
            miner_hotkey="5BaseHK",
            baseline_path=baseline_path,
            db_path=empty_db,
        ),
    }
    routes = {url: httpx.ASGITransport(app=app) for url, app in apps.items()}
    router = _MultiAppASGITransport(routes)

    async with httpx.AsyncClient(transport=router) as http_client:
        record = await run_forecast_round(
            round_id=0,
            miner_urls=list(apps.keys()),
            http_client=http_client,
            cohort_store=store,
            baseline=baseline,
            cohort_size=20,
            round_seed=722,
            miner_uids=[1, 2],
            miner_hotkeys={
                "http://127.0.0.1:8001": "5HonestHK",
                "http://127.0.0.1:8002": "5BaseHK",
            },
        )
    record["netuid"] = 722
    record["onchain_set_weights"] = {
        "netuid": 722,
        "uids": [1, 2],
        "weights": record["weights"],
        "success": True,
        "extrinsic_id": "8662510-2",
        "block_hash": "0xdeadbeef",
        "explorer_url": None,
    }
    log_path = tmp_path / "validator-onchain-722.jsonl"
    append_jsonl_record(log_path, record)
    assert audit_log_file(log_path) == (1, 2, 0)
    assert rescore_main([str(log_path)]) == 0


@pytest.mark.asyncio
async def test_v2_prospective_lifecycle_signed_outcomes_and_rescore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prospective lifecycle: T0 commit -> T0+72h outcome resolution -> signed hash -> 0 mismatches."""
    from contextlib import AsyncExitStack
    from subnet.protocol import ItemOutcome

    db_path = tmp_path / "prospective.db"
    store = _seed_v2_store(db_path)
    baseline = PublicBaseline.fit_from_records(
        store.load_chronological_split(split="train"), source="neon_production"
    )
    val_wallet = _make_wallet(tmp_path, "val_prospective")

    modes = [MinerMode.HONEST, MinerMode.TABULAR, MinerMode.BASELINE, MinerMode.LIAR]
    urls = [f"http://127.0.0.1:{8201 + idx}" for idx in range(len(modes))]
    wallets = {mode: _make_wallet(tmp_path, f"prosp_{mode.value}") for mode in modes}
    hotkeys = {mode: wallets[mode].hotkey.ss58_address for mode in modes}
    miner_hotkeys = {url: hotkeys[mode] for url, mode in zip(urls, modes)}

    apps = {
        url: create_app(
            mode=mode,
            offline_mode=True,
            baseline=baseline,
            miner_hotkey=hotkeys[mode],
            db_path=db_path,
        )
        for url, mode in zip(urls, modes)
    }
    routes = {url: httpx.ASGITransport(app=app) for url, app in apps.items()}
    cfg = ForecastScoringConfig.production_v2()
    t0 = MOCK_ANCHOR_TIMESTAMP

    async with AsyncExitStack() as stack:
        for app in apps.values():
            await stack.enter_async_context(app.router.lifespan_context(app))
        async with (
            MercariClient(offline_mode=True) as mercari_client,
            httpx.AsyncClient(transport=_MultiAppASGITransport(routes)) as http_client,
        ):
            pending = await run_forecast_round(
                round_id=0,
                miner_urls=urls,
                http_client=http_client,
                cohort_store=store,
                baseline=baseline,
                mercari_client=mercari_client,
                cohort_size=6,
                backtest_cohort=False,
                scoring_config=cfg,
                offline_mode=True,
                round_seed=72,
                wallet=val_wallet,
                miner_hotkeys=miner_hotkeys,
                now_ts=t0,
                horizon_hours=72.0,
            )
            assert pending["schema_version"] == "forecast_v2_pending"
            assert pending["data_origin"] == "prospective_live"
            assert pending["committed_miners"] == len(modes)
            cohort_id = str(pending["cohort_id"])
            stored_cohort = store.get_cohort(cohort_id)
            assert stored_cohort is not None
            assert stored_cohort["data_origin"] == "prospective_live"
            assert stored_cohort["resolved_at"] is None
            assert len(store.list_commitments(cohort_id)) == len(modes)

            matured_challenge = ForecastChallenge.model_validate_json(stored_cohort["payload_json"])
            sold_ids = {
                item.item_id for idx, item in enumerate(matured_challenge.items) if idx % 2 == 0
            }

            async def _resolved_spot_check(url: str) -> SpotCheckResult:
                item_id = url.rstrip("/").rsplit("/", 1)[-1]
                matching = next(it for it in matured_challenge.items if it.item_id == item_id)
                is_sold = item_id in sold_ids
                return SpotCheckResult(
                    item_id=item_id,
                    url=url,
                    exists=True,
                    price_jpy=int(round(matching.listed_price_jpy * 0.95))
                    if is_sold
                    else matching.listed_price_jpy,
                    status=ListingStatus.SOLD if is_sold else ListingStatus.ON_SALE,
                    title=matching.title,
                    brand=matching.brand,
                    category=matching.category,
                    created_timestamp=t0,
                )

            monkeypatch.setattr(mercari_client, "spot_check_url", _resolved_spot_check)

            resolved = await run_forecast_round(
                round_id=1,
                miner_urls=urls,
                http_client=http_client,
                cohort_store=store,
                baseline=baseline,
                mercari_client=mercari_client,
                cohort_size=6,
                backtest_cohort=False,
                scoring_config=cfg,
                offline_mode=True,
                round_seed=73,
                wallet=val_wallet,
                miner_hotkeys=miner_hotkeys,
                now_ts=t0 + 72 * 3600,
                horizon_hours=72.0,
            )

    assert resolved["schema_version"] == "forecast_v2"
    assert resolved["data_origin"] == "prospective_live"
    assert resolved["challenge"]["cohort_id"] == cohort_id
    assert resolved["scoring_config"]["skill_scale"] == pytest.approx(6.25)
    assert resolved["scoring_config"]["score_exponent"] == pytest.approx(2.0)

    stored_after = store.get_cohort(cohort_id)
    assert stored_after is not None
    assert stored_after["resolved_at"] == t0 + 72 * 3600

    outcomes_objs = [
        ItemOutcome.model_validate(resolved["outcomes"][item_id])
        for item_id in sorted(resolved["outcomes"])
    ]
    assert resolved["outcome_snapshot_hash"] == compute_outcome_snapshot_hash(outcomes_objs)
    assert resolved["outcome_validator_hotkey"] == val_wallet.hotkey.ss58_address
    assert verify_outcome_signature(
        cohort_id=cohort_id,
        outcome_snapshot_hash=resolved["outcome_snapshot_hash"],
        validator_hotkey=resolved["outcome_validator_hotkey"],
        validator_signature=resolved["outcome_validator_signature"],
    ) is True

    results = resolved["scoring_results"]
    assert results[hotkeys[MinerMode.BASELINE]]["score"] == 0.0
    assert (
        results[hotkeys[MinerMode.BASELINE]]["gate_failure_reason"]
        == "below_or_equal_public_baseline"
    )
    assert results[hotkeys[MinerMode.LIAR]]["score"] == 0.0
    assert results[hotkeys[MinerMode.LIAR]]["gate_failure_reason"] == "invalid_commitment_hash"

    log_path = tmp_path / "validator-prospective.jsonl"
    append_jsonl_record(log_path, resolved)
    assert audit_log_file(log_path) == (1, len(modes), 0)
    assert rescore_main([str(log_path)]) == 0


@pytest.mark.asyncio
async def test_v21_spearman_validator_agreement(tmp_path: Path) -> None:
    """Two independent V2.1 validators achieve Spearman rho >= 0.99 and (0, 0) mismatches."""
    from scripts.validator_agreement import compute_spearman_rho, evaluate_validator_agreement

    assert compute_spearman_rho([0.4, 0.2, 0.0, 0.0], [0.4, 0.2, 0.0, 0.0]) == pytest.approx(1.0)
    assert compute_spearman_rho([0.1, 0.2, 0.3], [0.3, 0.2, 0.1]) == pytest.approx(-1.0)

    db_path = tmp_path / "cohorts.db"
    store = _seed_v2_store(db_path, n=120)
    baseline = PublicBaseline.fit_from_records(
        store.load_chronological_split(split="train"), source="neon_production"
    )
    baseline_path = tmp_path / "public_baseline.json"
    baseline.save_json(baseline_path)
    store.close()

    summary = await evaluate_validator_agreement(
        cohort_size=24,
        round_seed=42,
        db_path=db_path,
        baseline_path=baseline_path,
    )
    assert summary["snapshot_hash_a"] == summary["snapshot_hash_b"]
    assert summary["spearman_rho"] >= 0.99
    assert (summary["rescore_mismatches_a"], summary["rescore_mismatches_b"]) == (0, 0)


@pytest.mark.asyncio
async def test_validator_sample_miners_k_parsing_and_deterministic_subset(tmp_path: Path) -> None:
    """--sample-miners-k parses cleanly and deterministically subsets miners per cohort_id."""
    args = parse_args(["--v2", "--sample-miners-k", "3"])
    assert args.v2 is True
    assert args.sample_miners_k == 3

    urls = [f"http://127.0.0.1:{8301 + idx}" for idx in range(5)]
    uids = [0, 1, 2, 3, 4]
    sel_a = _select_miner_targets("backtest-0-42", urls, uids, sample_miners_k=3)
    sel_b = _select_miner_targets("backtest-0-42", urls, uids, sample_miners_k=3)
    assert sel_a == sel_b
    assert len(sel_a[0]) == 3 and len(sel_a[1]) == 3

    db_path = tmp_path / "sample_k.db"
    store = _seed_v2_store(db_path, n=100)
    baseline = PublicBaseline.fit_from_records(
        store.load_chronological_split(split="train"), source="neon_production"
    )
    modes = [
        MinerMode.HONEST,
        MinerMode.TABULAR,
        MinerMode.BASELINE,
        MinerMode.HONEST,
        MinerMode.LIAR,
    ]
    apps = {
        url: create_app(
            mode=mode,
            offline_mode=True,
            baseline=baseline,
            miner_hotkey=f"hk-{idx}",
            db_path=db_path,
        )
        for idx, (url, mode) in enumerate(zip(urls, modes))
    }
    routes = {url: httpx.ASGITransport(app=app) for url, app in apps.items()}

    async with httpx.AsyncClient(transport=_MultiAppASGITransport(routes)) as http_client:
        rec_a = await run_forecast_round(
            round_id=0,
            miner_urls=urls,
            miner_uids=uids,
            http_client=http_client,
            cohort_store=store,
            baseline=baseline,
            cohort_size=12,
            round_seed=77,
            sample_miners_k=3,
        )
        rec_b = await run_forecast_round(
            round_id=0,
            miner_urls=urls,
            miner_uids=uids,
            http_client=http_client,
            cohort_store=store,
            baseline=baseline,
            cohort_size=12,
            round_seed=77,
            sample_miners_k=3,
        )
    assert len(rec_a["miners"]) == 3
    assert [m["uid"] for m in rec_a["miners"]] == sel_a[1] or [
        m["miner_url"] for m in rec_a["miners"]
    ] == [m["miner_url"] for m in rec_b["miners"]]
    assert {m["miner_url"] for m in rec_a["miners"]} == {m["miner_url"] for m in rec_b["miners"]}


@pytest.mark.asyncio
async def test_v21_gateway_resale_search_limit_100_and_network_status(tmp_path: Path) -> None:
    """Gateway V2.1: POST /resale/search limit=100 from CohortStore & GET /network/status."""
    db_path = tmp_path / "undercover.db"
    store = CohortStore(db_path=db_path)
    start = datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(120):
        sold = i % 2 == 0
        listed = 15000 + (i % 5) * 2000
        first_seen = start + timedelta(hours=4 * i)
        rows.append(
            {
                "source_item_id": f"m7{i:010d}",
                "brand": "Undercover",
                "category": "Outerwear",
                "title": f"Undercover Archive Jacket {i}",
                "condition": "good",
                "size": "3",
                "listed_price_jpy": listed,
                "sold_within_72h": sold,
                "clearing_price_jpy": int(round(listed * 0.92)) if sold else listed,
                "first_seen_at": first_seen.isoformat(),
                "resolved_at": (first_seen + timedelta(hours=72)).isoformat(),
                "data_origin": "neon_production",
            }
        )
    assert store.upsert_historical_records(rows) == 120
    baseline = PublicBaseline.fit_from_records(
        store.load_chronological_split(split="train"), source="neon_production"
    )
    baseline_path = tmp_path / "public_baseline.json"
    baseline.save_json(baseline_path)
    store.close()

    app = create_gateway_app(
        miner_urls=[],
        offline_mode=True,
        log_dirs=[tmp_path / "logs"],
        db_path=db_path,
        baseline_path=baseline_path,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
            search_resp = await client.post(
                "/resale/search",
                json={"brand": "Undercover", "limit": 100},
            )
            assert search_resp.status_code == 200, search_resp.text
            search_data = search_resp.json()
            assert search_data["source"] == "neon_production"
            assert len(search_data["listings"]) == 100
            assert search_data["metrics"]["total_listings"] == 120

            status_resp = await client.get("/network/status")
            assert status_resp.status_code == 200, status_resp.text
            status_data = status_resp.json()
            assert "netuid" in status_data
            assert status_data["corpus"]["total_records"] == 120
            assert "latest_testnet_round" in status_data
            assert "latest_demo_round" in status_data




"""Integration tests for miner apps, validator round, JSONL rescore, and gateway."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import bittensor as bt
import httpx
import pytest

from subnet.gateway import create_gateway_app
from subnet.mercari import MOCK_ANCHOR_TIMESTAMP, MercariClient, build_mercari_url
from subnet.miner import MinerMode, create_app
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
            assert search_data["source"] == "mercari_offline"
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
    """Metagraph discovery filters inactive/self/invalid axons and SetWeights executes cleanly."""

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
        MinerTarget(uid=4, hotkey="miner_hk_4", url="https://miner4.example.com:8443"),
    ]

    receipt = submit_weights_onchain(
        uids=[t.uid for t in targets],
        weights=[0.7, 0.3],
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
    assert called_intent.uids == [1, 4]
    assert called_intent.weights == [0.7, 0.3]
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

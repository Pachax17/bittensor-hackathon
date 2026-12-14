#!/usr/bin/env python3
"""Watch Bittensor Testnet blocks and submit RegisterSubnet as soon as the rate-limit window opens."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Any

import bittensor as bt
import bittensor._generated.storage as s

BLOCK_TIME_SECONDS = 12
RAO_PER_TAO = 1_000_000_000
LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "testnet_subnet_created.json"

FATAL_ERROR_TOKENS = ("InsufficientBalance", "Payment", "BadProof")
STALE_NONCE_TOKENS = ("Outdated", "Stale", "AncientBirthBlock")
TRANSIENT_ERROR_TOKENS = (
    "RateLimit",
    "rate_limited",
    "Invalid",
    "invalid_argument",
    "submission_outcome_unknown",
    "Usurped",
    "Dropped",
    "TemporarilyBanned",
    "Already Imported",
    "Priority",
    "Outdated",
    "Stale",
    "AncientBirthBlock",
)


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Wait for the Bittensor NetworkRateLimit block window and register a subnet."
    )
    parser.add_argument("--wallet", default="mekke-validator", help="Coldkey wallet name.")
    parser.add_argument("--hotkey", default="default", help="Hotkey name.")
    parser.add_argument("--network", default="test", help="Bittensor network (e.g. test, finney).")
    parser.add_argument(
        "--attempts",
        type=int,
        default=12,
        help="Maximum RegisterSubnet attempts once the target block window opens.",
    )
    parser.add_argument(
        "--keep-waiting",
        action="store_true",
        help="If another team grabs the slot first, recompute last_reg + nrl and keep waiting.",
    )
    parser.add_argument(
        "--tip-tao",
        type=float,
        default=5.0,
        help="Initial priority tip in TAO for RegisterSubnet extrinsic.",
    )
    parser.add_argument(
        "--tip-step-tao",
        type=float,
        default=0.25,
        help="Additional priority tip in TAO added on each retry attempt.",
    )
    return parser.parse_args()


def tao_to_rao(val: float) -> int:
    """Convert a TAO amount to integer Rao."""
    return int(round(val * RAO_PER_TAO))


def compute_tip_rao(base_tip_rao: int, attempt: int, tip_step_rao: int) -> int:
    """Compute the priority tip in Rao for a zero-indexed attempt."""
    return base_tip_rao + attempt * tip_step_rao


def get_owned_subnets(sub: bt.Subtensor, sm: Any, coldkey_ss58: str) -> list[int]:
    """Return sorted NetUIDs owned by the given coldkey SS58 address."""
    owners = dict(sub.query_map(sm.SubnetOwner))
    return sorted(int(k) for k, v in owners.items() if str(v) == coldkey_ss58)


def get_last_registered_at(sub: bt.Subtensor, sm: Any) -> int:
    """Return the highest block number at which any subnet was registered."""
    reg_map = dict(sub.query_map(sm.NetworkRegisteredAt))
    if not reg_map:
        return 0
    return max(int(v) for v in reg_map.values())


def format_eta(blocks_left: int) -> str:
    """Format an approximate duration string for a block count."""
    eta_sec = max(0, blocks_left) * BLOCK_TIME_SECONDS
    mins, secs = divmod(eta_sec, 60)
    return f"~{mins}m{secs:02d}s"


def save_created_record(
    my_nets: list[int],
    res: Any | None = None,
) -> int | None:
    """Persist subnet creation metadata to logs/testnet_subnet_created.json and return primary netuid."""
    data = res.data if res is not None and isinstance(getattr(res, "data", None), dict) else {}
    netuid = data.get("netuid")
    if netuid is not None:
        netuid = int(netuid)
    elif my_nets:
        netuid = my_nets[-1]

    payload = {
        "netuid": netuid,
        "my_nets": my_nets,
        "extrinsic_id": getattr(res, "extrinsic_id", None) if res is not None else None,
        "block_hash": getattr(res, "block_hash", None) if res is not None else None,
        "explorer_url": getattr(res, "explorer_url", None) if res is not None else None,
    }
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return netuid


def extract_error_text(res_or_text: Any) -> str:
    """Extract normalized searchable error text from an ExtrinsicResult or string."""
    if isinstance(res_or_text, str):
        return res_or_text
    res_dict = res_or_text.to_dict() if hasattr(res_or_text, "to_dict") else {}
    parts = (
        getattr(res_or_text, "message", None) or "",
        getattr(res_or_text, "error", None) or "",
        res_dict.get("error", ""),
        res_dict.get("data", ""),
    )
    return " ".join(str(part) for part in parts if part)


def is_fatal_error(res_or_text: Any) -> bool:
    """Return True if the failure is fatal and retrying cannot succeed."""
    err_text = extract_error_text(res_or_text)
    return any(token in err_text for token in FATAL_ERROR_TOKENS)


def should_reset_nonce(res_or_text: Any) -> bool:
    """Return True if the failure indicates a stale nonce or expired mortal era."""
    err_lower = extract_error_text(res_or_text).lower()
    return any(token.lower() in err_lower for token in STALE_NONCE_TOKENS)


def is_transient_error(res_or_text: Any) -> bool:
    """Return True if the failure is a transient mempool, rate-limit, or RPC error."""
    if is_fatal_error(res_or_text):
        return False
    err_lower = extract_error_text(res_or_text).lower()
    return any(token.lower() in err_lower for token in TRANSIENT_ERROR_TOKENS)


def report_success(my_nets: list[int], res: Any | None = None) -> int:
    """Save created subnet metadata and print success instructions."""
    netuid = save_created_record(my_nets, res=res)
    print(f"SUCCESS! Owned NetUID(s): {my_nets}", flush=True)
    print(f"Saved record to {LOG_PATH}", flush=True)
    print(f"Next: NETUID={netuid} ./scripts/testnet_setup.sh", flush=True)
    return 0


def reconnect_subtensor(sub: bt.Subtensor | None, network: str) -> bt.Subtensor:
    """Close any existing Subtensor connection cleanly and open a fresh one."""
    if sub is not None:
        try:
            sub.close()
        except Exception:
            pass
    return bt.Subtensor(network=network)


def main() -> int:
    """Run the RegisterSubnet block watcher."""
    args = parse_args()
    if args.attempts < 1:
        print("[error] --attempts must be >= 1", file=sys.stderr, flush=True)
        return 1
    if args.tip_tao < 0 or args.tip_step_tao < 0:
        print("[error] --tip-tao and --tip-step-tao must be >= 0", file=sys.stderr, flush=True)
        return 1

    tip_rao = tao_to_rao(args.tip_tao)
    tip_step_rao = tao_to_rao(args.tip_step_tao)

    wallet = bt.Wallet(name=args.wallet, hotkey=args.hotkey)
    sub = bt.Subtensor(network=args.network)
    sm = s.SubtensorModule
    coldkey_ss58 = wallet.coldkeypub.ss58_address

    try:
        my_nets = get_owned_subnets(sub, sm, coldkey_ss58)
        if my_nets:
            print(f"Already own NetUID(s): {my_nets}", flush=True)
            print(f"Next: NETUID={my_nets[0]} ./scripts/testnet_setup.sh", flush=True)
            return 0

        print(
            f"Unlocking coldkey '{args.wallet}' ({coldkey_ss58}) on network='{args.network}'...",
            flush=True,
        )
        wallet.unlock_coldkey()
        print(
            f"Priority tip config: base={args.tip_tao} TAO ({tip_rao} rao), "
            f"step=+{args.tip_step_tao} TAO ({tip_step_rao} rao)/attempt",
            flush=True,
        )

        while True:
            try:
                my_nets = get_owned_subnets(sub, sm, coldkey_ss58)
                if my_nets:
                    return report_success(my_nets)

                nrl = int(sub.query(sm.NetworkRateLimit))
                last_reg = get_last_registered_at(sub, sm)
                target = last_reg + nrl
                blk = int(sub.block)
                blocks_left = max(0, target - blk)
                print(
                    f"[window] block={blk} last_reg={last_reg} nrl={nrl} target={target} "
                    f"blocks_left={blocks_left} ({format_eta(blocks_left)})",
                    flush=True,
                )

                while target - blk > 2:
                    remaining = target - blk
                    delta = 10 if remaining > 20 else (5 if remaining > 6 else 1)
                    step = min(target - 2, blk + delta)
                    header = sub.wait_for_block(step)
                    blk = int(header.number)
                    left = max(0, target - blk)
                    print(
                        f"[wait] block={blk} target={target} blocks_left={left} ({format_eta(left)})",
                        flush=True,
                    )

                my_nets = get_owned_subnets(sub, sm, coldkey_ss58)
                if my_nets:
                    return report_success(my_nets)

                plan = sub.plan(bt.RegisterSubnet(), wallet)
                unsigned_0: Any | None = sub.prepare_call(
                    plan.call,
                    address=coldkey_ss58,
                    crypto_type=wallet.coldkeypub.crypto_type,
                    nonce=None,
                    tip=tip_rao,
                )
                sig_0: bytes | None = wallet.coldkey.sign(unsigned_0.payload)
                base_nonce: int | None = unsigned_0.nonce
                print(
                    f"[pre-sign] block={blk} target={target} nonce={base_nonce} "
                    f"tip_tao={tip_rao / RAO_PER_TAO:.4f}",
                    flush=True,
                )

                if blk < target - 1:
                    header = sub.wait_for_block(target - 1)
                    blk = int(header.number)
                    print(
                        f"[ready] block={blk} target={target} (submitting into window)",
                        flush=True,
                    )

                for attempt in range(args.attempts):
                    my_nets = get_owned_subnets(sub, sm, coldkey_ss58)
                    if my_nets:
                        return report_success(my_nets)

                    new_last = get_last_registered_at(sub, sm)
                    if new_last > last_reg:
                        my_nets = get_owned_subnets(sub, sm, coldkey_ss58)
                        if my_nets:
                            return report_success(my_nets)
                        print(
                            f"[competitor] Slot taken at block {new_last} before attempt {attempt + 1}.",
                            flush=True,
                        )
                        break

                    current_tip_rao = compute_tip_rao(tip_rao, attempt, tip_step_rao)
                    if attempt == 0 and unsigned_0 is not None and sig_0 is not None:
                        unsigned = unsigned_0
                        sig = sig_0
                    else:
                        unsigned = sub.prepare_call(
                            plan.call,
                            address=coldkey_ss58,
                            crypto_type=wallet.coldkeypub.crypto_type,
                            nonce=base_nonce,
                            tip=current_tip_rao,
                        )
                        if base_nonce is None:
                            base_nonce = unsigned.nonce
                        sig = wallet.coldkey.sign(unsigned.payload)

                    print(
                        f"[attempt {attempt + 1}/{args.attempts}] block={blk} "
                        f"nonce={unsigned.nonce} tip_tao={unsigned.tip / RAO_PER_TAO:.4f} "
                        "submitting RegisterSubnet...",
                        flush=True,
                    )
                    res = sub.submit_signature(
                        unsigned,
                        sig,
                        policy=bt.Policy(allow_raw_calls=True),
                        wait_for_inclusion=False,
                        wait_for_finalization=False,
                    )
                    print(res.to_dict(), flush=True)

                    if res.success:
                        print(
                            f"[mempool] Accepted into pool at block={blk}; "
                            f"waiting for block {blk + 1} to verify inclusion...",
                            flush=True,
                        )
                        header = sub.wait_for_block(blk + 1)
                        blk = int(header.number)
                        continue

                    if is_fatal_error(res):
                        print(
                            f"[fatal] Non-recoverable failure: {res.to_dict()}",
                            file=sys.stderr,
                            flush=True,
                        )
                        return 1

                    if should_reset_nonce(res):
                        print(
                            f"[stale] Stale nonce/era detected ({extract_error_text(res)}); "
                            "resetting base_nonce for next attempt.",
                            flush=True,
                        )
                        base_nonce = None
                        unsigned_0 = None
                        sig_0 = None

                    if is_transient_error(res):
                        print(
                            f"[transient] Pool/rate-limit rejection: {extract_error_text(res)}",
                            flush=True,
                        )
                        if attempt + 1 < args.attempts:
                            print(f"[wait-next] Waiting for block {blk + 1}...", flush=True)
                            header = sub.wait_for_block(blk + 1)
                            blk = int(header.number)
                        continue

                    print(
                        f"[error] Unexpected submission failure: {res.to_dict()}",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 1

                my_nets = get_owned_subnets(sub, sm, coldkey_ss58)
                if my_nets:
                    return report_success(my_nets)

                new_nrl = int(sub.query(sm.NetworkRateLimit))
                new_last = get_last_registered_at(sub, sm)
                new_target = new_last + new_nrl
                if args.keep_waiting:
                    print(
                        f"[keep-waiting] No subnet owned yet (last_reg={new_last}, "
                        f"nrl={new_nrl}, next_target={new_target}). Reconnecting for next window...",
                        flush=True,
                    )
                    sub = reconnect_subtensor(sub, args.network)
                    continue

                print(
                    f"[exhausted] Failed after {args.attempts} attempts. "
                    f"Updated target block: {new_target} (last_reg={new_last}, nrl={new_nrl}).",
                    file=sys.stderr,
                    flush=True,
                )
                return 1

            except Exception as exc:
                if is_fatal_error(str(exc)):
                    print(f"[fatal] {exc}", file=sys.stderr, flush=True)
                    return 1
                print(
                    f"[reconnect] Transient RPC/WebSocket error: {exc}. "
                    "Sleeping 3s and reconnecting...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(3)
                sub = reconnect_subtensor(sub, args.network)
                continue

    except KeyboardInterrupt:
        print("\n[interrupted] Watcher stopped cleanly.", file=sys.stderr, flush=True)
        return 130
    finally:
        try:
            sub.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())

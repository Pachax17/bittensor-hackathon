#!/usr/bin/env python3
"""Watch Bittensor Testnet blocks and submit RegisterSubnet as soon as the rate-limit window opens."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

import bittensor as bt
import bittensor._generated.storage as s

BLOCK_TIME_SECONDS = 12
LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "testnet_subnet_created.json"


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
    return parser.parse_args()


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


def is_rate_limit_error(res: Any) -> bool:
    """Check whether a failed ExtrinsicResult indicates a rate-limit error."""
    res_dict = res.to_dict()
    err_text = f"{res.message or ''} {res.error or ''} {res_dict.get('error', '')}"
    return "RateLimit" in err_text or "rate_limited" in err_text


def main() -> int:
    """Run the RegisterSubnet block watcher."""
    args = parse_args()

    wallet = bt.Wallet(name=args.wallet, hotkey=args.hotkey)
    sub = bt.Subtensor(network=args.network)
    sm = s.SubtensorModule
    coldkey_ss58 = wallet.coldkeypub.ss58_address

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

    while True:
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

        while target - blk > 1:
            remaining = target - blk
            delta = 10 if remaining > 20 else (5 if remaining > 6 else 1)
            step = min(target - 1, blk + delta)
            header = sub.wait_for_block(step)
            blk = int(header.number)
            left = max(0, target - blk)
            print(
                f"[wait] block={blk} target={target} blocks_left={left} ({format_eta(left)})",
                flush=True,
            )

        for attempt in range(args.attempts):
            my_nets = get_owned_subnets(sub, sm, coldkey_ss58)
            if my_nets:
                netuid = save_created_record(my_nets)
                print(f"SUCCESS! Owned NetUID(s): {my_nets}", flush=True)
                print(f"Saved record to {LOG_PATH}", flush=True)
                print(f"Next: NETUID={netuid} ./scripts/testnet_setup.sh", flush=True)
                return 0

            print(
                f"[attempt {attempt + 1}/{args.attempts}] block={blk} submitting RegisterSubnet...",
                flush=True,
            )
            res = sub.execute(bt.RegisterSubnet(), wallet, wait_for_finalization=False)
            print(res.to_dict(), flush=True)

            if res.success:
                my_nets = get_owned_subnets(sub, sm, coldkey_ss58)
                netuid = save_created_record(my_nets, res=res)
                print(f"SUCCESS! Owned NetUID(s): {my_nets}", flush=True)
                print(f"Saved record to {LOG_PATH}", flush=True)
                print(f"Next: NETUID={netuid} ./scripts/testnet_setup.sh", flush=True)
                return 0

            if is_rate_limit_error(res):
                if attempt + 1 < args.attempts:
                    print(f"[rate-limit] Waiting for block {blk + 1}...", flush=True)
                    header = sub.wait_for_block(blk + 1)
                    blk = int(header.number)
                continue

            print(f"[error] Non-rate-limit failure: {res.to_dict()}", file=sys.stderr, flush=True)
            return 1

        new_nrl = int(sub.query(sm.NetworkRateLimit))
        new_last = get_last_registered_at(sub, sm)
        new_target = new_last + new_nrl
        if args.keep_waiting and new_last > last_reg:
            print(
                f"[keep-waiting] Slot taken at block {new_last}. "
                f"Recomputing target: {new_last} + {new_nrl} = {new_target}.",
                flush=True,
            )
            continue

        print(
            f"[exhausted] Failed after {args.attempts} attempts. "
            f"Updated target block: {new_target} (last_reg={new_last}, nrl={new_nrl}).",
            file=sys.stderr,
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

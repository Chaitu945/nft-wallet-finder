#!/usr/bin/env python3
"""
Find which of your wallets hold NFTs from a specific collection.
Accepts either a contract address (auto-detects chain) or an OpenSea URL/slug.
Supports Ethereum, Robinhood Chain, Ink Chain, and Arc Chain.
Supports ERC-721 and ERC-1155.

Usage:
    python find_holders.py 0xCONTRACT_ADDRESS --wallets wallets.txt
    python find_holders.py https://opensea.io/collection/slug --wallets wallets.txt
    python find_holders.py slug-name --wallets wallets.txt
"""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from typing import List, Dict, Optional, Tuple
import requests

def load_env(path: str = ".env") -> None:
    """Load KEY=value lines from .env so private RPC URLs stay out of the code."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


load_env()

CHAINS: List[Tuple[str, str]] = [
    ("rh", "https://rpc.mainnet.chain.robinhood.com"),
    ("eth", "https://eth.drpc.org"),
    ("ink", "https://rpc-gel.inkonchain.com"),
]

# Arc needs your own RPC URL: set ARC_RPC_URL in .env
if os.environ.get("ARC_RPC_URL"):
    CHAINS.append(("arc", os.environ["ARC_RPC_URL"]))

CHAIN_NAMES = {
    "eth": "Ethereum",
    "rh": "Robinhood Chain",
    "ink": "Ink Chain",
    "arc": "Arc Chain",
}

OPENSEA_CHAIN_MAP = {
    "ethereum": "eth",
    "robinhood": "rh",
    "ink": "ink",
    "arc": "arc",
}


def normalize_address(addr: str) -> str:
    return addr.lower()


def rpc_call(rpc_url: str, method: str, params: list, timeout: int = 10, retries: int = 3) -> dict:
    payload = {
        "jsonrpc": "2.0",
        "method": method,
        "params": params,
        "id": 1,
    }
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}

    last_error = None
    for attempt in range(retries):
        r = None
        try:
            r = requests.post(rpc_url, json=payload, headers=headers, timeout=timeout)
            r.raise_for_status()
            data = r.json()
            if "error" in data:
                raise RuntimeError(f"RPC error: {data['error']}")
            return data["result"]
        except (requests.exceptions.RequestException, RuntimeError) as e:
            last_error = e
            status_code = getattr(r, "status_code", None)
            if status_code == 429:
                sleep_time = (attempt + 1) * 2
                print(f"  RPC rate-limited, retrying in {sleep_time}s...", file=sys.stderr)
                time.sleep(sleep_time)
            elif attempt < retries - 1:
                time.sleep(0.5 * (attempt + 1))
            else:
                raise last_error
    raise last_error


def get_code(rpc_url: str, contract: str) -> str:
    return rpc_call(rpc_url, "eth_getCode", [contract, "latest"])


def erc721_balance(rpc_url: str, contract: str, wallet: str) -> int:
    data = "0x70a08231000000000000000000000000" + wallet[2:]
    result = rpc_call(rpc_url, "eth_call", [{"to": contract, "data": data}, "latest"])
    return int(result, 16) if result and result != "0x" else 0


def erc1155_balance(rpc_url: str, contract: str, wallet: str, token_id: int = 0) -> int:
    data = (
        "0x00fdd58e"
        + "000000000000000000000000" + wallet[2:]
        + format(token_id, "064x")
    )
    result = rpc_call(rpc_url, "eth_call", [{"to": contract, "data": data}, "latest"])
    return int(result, 16) if result and result != "0x" else 0


def detect_standard(rpc_url: str, contract: str) -> str:
    def supports_interface(iface_hex: str) -> bool:
        data = "0x01ffc9a7000000000000000000000000000000000000000000" + iface_hex
        try:
            result = rpc_call(rpc_url, "eth_call", [{"to": contract, "data": data}, "latest"])
            return int(result, 16) == 1
        except Exception:
            return False

    if supports_interface("80ac58cd"):
        return "ERC721"
    if supports_interface("d9b67a26"):
        return "ERC1155"
    return "UNKNOWN"


def extract_slug(input_value: str) -> Optional[str]:
    """Extract OpenSea slug from URL or return slug directly."""
    if input_value.startswith("http"):
        # https://opensea.io/collection/<slug> or https://opensea.io/<slug>
        m = re.search(r"opensea\.io/(?:collection/|assets/|)([^/?#]+)", input_value)
        return m.group(1) if m else None
    if re.match(r"^[a-zA-Z0-9_-]+$", input_value) and not input_value.startswith("0x"):
        return input_value
    return None


def parse_collection_page(html: str) -> Optional[Tuple[str, str]]:
    """Return (opensea_chain, contract_address) from a collection page's item links."""
    links = re.findall(r"/item/([a-z0-9_-]+)/(0x[a-fA-F0-9]{40})/", html)
    if not links:
        return None
    # The page can also link to other collections, so take the most common contract.
    chain, address = Counter((c, normalize_address(a)) for c, a in links).most_common(1)[0][0]
    return chain, address


def resolve_opensea_slug(slug: str) -> Tuple[str, str]:
    """Return (chain_key, contract_address), or raise ValueError explaining the problem."""
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        r = requests.get(f"https://opensea.io/collection/{slug}", headers=headers, timeout=15)
    except requests.exceptions.RequestException as e:
        raise ValueError(f"Could not reach OpenSea ({type(e).__name__}).")
    if r.status_code == 404:
        raise ValueError(f"OpenSea has no collection called '{slug}'.")
    if r.status_code != 200:
        raise ValueError(f"OpenSea returned HTTP status {r.status_code}.")

    found = parse_collection_page(r.text)
    if not found:
        raise ValueError("Could not find the contract address on the OpenSea page.")
    chain, address = found
    if chain not in OPENSEA_CHAIN_MAP:
        raise ValueError(f"This collection is on '{chain}', which is not supported.")
    return OPENSEA_CHAIN_MAP[chain], address


def find_chain(contract: str, forced_chain: Optional[str] = None, custom_rpc: Optional[str] = None) -> Tuple[str, str]:
    if custom_rpc:
        chain_key = forced_chain or "custom"
        return chain_key, custom_rpc

    chains_to_try = CHAINS
    if forced_chain:
        chains_to_try = [(k, url) for k, url in CHAINS if k == forced_chain]
        if not chains_to_try:
            print(f"No RPC configured for {CHAIN_NAMES.get(forced_chain, forced_chain)}.")
            sys.exit(1)

    print("Probing chains...")
    for chain_key, rpc_url in chains_to_try:
        try:
            code = get_code(rpc_url, contract)
            if code and code != "0x":
                print(f"  Found contract on {CHAIN_NAMES.get(chain_key, chain_key)}")
                return chain_key, rpc_url
        except Exception as e:
            print(f"  {CHAIN_NAMES.get(chain_key, chain_key)}: not found or RPC error ({e})")
            continue

    print("Contract not found on any configured chain.")
    sys.exit(1)


def load_wallets(path: str) -> List[str]:
    wallets = []
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("0x") and len(line) == 42:
                wallets.append(normalize_address(line))
            else:
                print(f"Skipping invalid address: {line}", file=sys.stderr)
    return wallets


def main():
    parser = argparse.ArgumentParser(description="Find which wallets hold NFTs from a collection")
    parser.add_argument("input", help="Contract address (0x...) or OpenSea URL/slug")
    parser.add_argument("--wallets", default="wallets.txt", help="File with one wallet address per line")
    parser.add_argument("--chain", choices=["eth", "rh", "ink", "arc"], help="Force a specific chain")
    parser.add_argument("--rpc", help="Custom RPC URL (overrides chain defaults)")
    parser.add_argument("--token-id", type=int, default=0, help="For ERC-1155: token ID to check (default 0)")
    parser.add_argument("--delay", type=float, default=0.05, help="Seconds between RPC calls")
    args = parser.parse_args()

    slug = extract_slug(args.input)
    chain_key = args.chain
    if slug:
        print(f"Looking up on OpenSea: {slug}")
        try:
            chain_key, contract = resolve_opensea_slug(slug)
        except ValueError as e:
            print(f"{e}\nTry the contract address instead (Copy address on the OpenSea page).")
            sys.exit(1)
        print(f"  Contract: {contract}")
    else:
        contract = normalize_address(args.input)

    wallets = load_wallets(args.wallets)
    if not wallets:
        print(f"No valid wallets found in {args.wallets}")
        sys.exit(1)

    chain_key, rpc_url = find_chain(contract, chain_key, args.rpc)
    chain_display = CHAIN_NAMES.get(chain_key, chain_key)

    print(f"\nChain: {chain_display}")
    print(f"Checking {len(wallets)} wallet(s) for collection {contract}")

    standard = detect_standard(rpc_url, contract)
    print(f"Detected standard: {standard}")

    if standard == "UNKNOWN":
        print("Could not detect token standard. Treating as ERC-721.")
        standard = "ERC721"

    holders: List[Dict] = []
    for wallet in wallets:
        try:
            if standard == "ERC721":
                balance = erc721_balance(rpc_url, contract, wallet)
            else:
                balance = erc1155_balance(rpc_url, contract, wallet, args.token_id)

            if balance > 0:
                holders.append({"wallet": wallet, "balance": balance})
                print(f"  {wallet}: {balance}")
            else:
                print(f"  {wallet}: 0")
        except Exception as e:
            print(f"  {wallet}: ERROR ({e})")
        time.sleep(args.delay)

    print("\n--- SUMMARY ---")
    print(f"Holders found: {len(holders)}")
    for h in holders:
        print(f"  {h['wallet']}: {h['balance']}")

    out_file = f"holders_{chain_key}_{contract}.json"
    with open(out_file, "w") as f:
        json.dump({
            "chain": chain_display,
            "contract": contract,
            "collection_name": slug,
            "standard": standard,
            "holders": holders,
        }, f, indent=2)
    print(f"Saved results to {out_file}")


if __name__ == "__main__":
    main()

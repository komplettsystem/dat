"""Synthetic customer files with known planted errors. No real customer data."""
import csv
import json
import random
from pathlib import Path

NOUNS = ["Jacket", "Backpack", "Kettle", "Desk Lamp", "Sneakers", "Headphones", "Coffee Grinder", "Wallet"]
ADJ = ["Classic", "Lightweight", "Compact", "Premium", "Urban", "Vintage"]
COLOURS = ["red", "navy blue", "black", "white", "forest green", "grey"]


def _de_price(p: float, euro: bool) -> str:
    s = f"{p:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return s + (" €" if euro else "")


MATERIALS = ["cotton", "leather", "wool", "steel", "plastic"]
CATEGORY = {"Jacket": "Jackets & Coats", "Backpack": "Bags & Backpacks", "Kettle": "Kitchen Appliances", "Desk Lamp": "Lighting",
            "Sneakers": "Shoes", "Headphones": "Audio", "Coffee Grinder": "Kitchen Appliances", "Wallet": "Wallets & Accessories"}
CATEGORY_DE = {"Jackets & Coats": "Jacken & Mäntel", "Bags & Backpacks": "Taschen & Rucksäcke", "Kitchen Appliances": "Küchengeräte",
               "Lighting": "Beleuchtung", "Shoes": "Schuhe", "Audio": "Audio", "Wallets & Accessories": "Portemonnaies"}


def make_retail(d: Path, n=600, seed=1, broken_links=False, german_stock=False, price_scale=1.0, german_categories=False):
    """A messy catalog (German number format, yes/no stock, own column names) plus a separate stock file."""
    rng = random.Random(seed)
    d.mkdir(parents=True, exist_ok=True)
    skus = [f"A-{1000 + i}" for i in range(n)]
    with open(d / "catalog.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["sku", "product_name", "price_eur", "colour", "in_stock", "link", "long_text", "image_url", "category"])
        for i, sku in enumerate(skus):
            noun, adj = NOUNS[(i * 7) % len(NOUNS)], ADJ[i % len(ADJ)]
            true_colour, material = COLOURS[i % len(COLOURS)], MATERIALS[i % len(MATERIALS)]
            # the colour column: empty in 1 of 5 rows, a different colour than the text says in 1 of 10 (rows 3, 13, ...)
            colour = "" if i % 5 == 0 else COLOURS[(i + 1) % len(COLOURS)] if i % 10 == 3 else true_colour
            label = CATEGORY[noun]
            w.writerow([sku, f"  {adj} {noun} {i} ", _de_price(rng.uniform(5, 1500) * price_scale, i % 2 == 0), colour,
                        rng.choice(["ja", "nein"] if german_stock else ["yes", "no", "YES"]),
                        "n/a" if broken_links else f"https://shop.example/p/{sku}",
                        f"{adj} {noun.lower()} in {true_colour}, made of {material}, model {i}.",
                        f"https://cdn.shop.example/img/{sku}.jpg", CATEGORY_DE[label] if german_categories else label])
    with open(d / "stock.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["item_id", "qty"])
        for sku in skus[: int(n * 0.95)]:
            w.writerow([sku.lower(), rng.randint(0, 80)])
    return d / "catalog.csv", d / "stock.csv"


def make_events(d: Path, n=500, seed=1):
    rng = random.Random(seed)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "events.jsonl", "w") as f:
        for i in range(n):
            evt = rng.choices(["pv", "atc", "buy"], [80, 15, 5])[0]
            f.write(json.dumps({"ts": 1_760_000_000_000 + i * 1000, "evt": evt, "user": {"id": f"u{rng.randint(1, 50)}"},
                                "item": f"A-{rng.randint(1000, 1100)}", "amount": f"{rng.uniform(5, 300):.2f}" if evt == "buy" else None}) + "\n")
    return d / "events.jsonl"


def make_leads(d: Path, n=300, seed=1, bad_email_share=0.0):
    rng = random.Random(seed)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "leads.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ref", "mail", "product", "created", "cc", "gdpr_ok"])
        for i in range(n):
            mail = "not-an-email" if rng.random() < bad_email_share else f"Person{i}@Example.com"
            w.writerow([f"L{i}", mail, rng.choice(["Auto", "Gesundheit", "Leben", "Haus"]),
                        f"2026-11-{1 + i % 28:02d} 10:15:00", rng.choice(["DE", "IT", "FR", ""]), rng.choice(["ja", "nein"])])
    return d / "leads.csv"


def make_two_feeds(d: Path, n=400, seed=1, overlap=0.97, duplicates=3):
    """Two feeds from different systems: a csv with product data (keys padded and in mixed case) and a jsonl.gz with
    stock data (lowercase keys, nested quantity). `overlap` of the products appear in both; some stock keys are listed twice."""
    import gzip
    rng = random.Random(seed)
    d.mkdir(parents=True, exist_ok=True)
    keys = [f"A-{1000 + i}" for i in range(n)]
    with open(d / "shop.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["product_id", "name", "price", "url"])
        for i, k in enumerate(keys):
            w.writerow([f" {k} " if i % 7 == 0 else k.lower() if i % 5 == 0 else k, f"Item {i}", f"{rng.uniform(5, 300):.2f}", f"https://shop.example/p/{k}"])
    covered = keys[: int(n * overlap)] if overlap < 1 else keys
    lines = []
    for k in covered:
        lines.append({"article": k.lower(), "in_stock": rng.choice(["yes", "no"]), "stock": {"qty": rng.randint(0, 50)}, "warehouse": "DE-1"})
    lines += [dict(lines[i], stock={"qty": 999}) for i in range(duplicates)]  # a second, wrong line for the same article
    with gzip.open(d / "inventory.jsonl.gz", "wt") as f:
        f.write("\n".join(json.dumps(x) for x in lines) + "\n")
    return d / "shop.csv", d / "inventory.jsonl.gz"

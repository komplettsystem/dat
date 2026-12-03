"""A made-up product catalog for a first try: what a small shop's own export might look like, not quite in the Google or Meta layout.

One row per variant ("child"): a parent product (parent_sku) comes in several colors and sizes, and every row repeats the parent's name, brand,
category and description. Prices are written the German way (1.249,00), the words are German (neu, ja, schwarz, Herren), the category is one path
in one column, the weight is in grams. About one row in 70 has no EAN and one in 200 has no description, so the check has something to report.
Some facts are only in the text, for the enrichment step to find: for about a third of the products that come in one color the color column is empty and the
title ends in "in <color>"; for about one in eight gendered products the gender column is empty and the title says Herren or Damen; the jackets for children
say Kinder in the title and have sizes such as 104; about one in five pieces of clothing names its pattern in the description (gestreift, kariert, Tarnmuster).
Brands, models and the shop's address are invented. Every row is the same on every call, so the same file always gives the same structure.
FILE_NAME changes whenever the content changes: a customer's feed is named after its file and a locked mapping belongs to that name and its columns, so a new
file name makes the engine look at the new text instead of reusing a mapping made for the old file."""
import csv
import io
import random
from functools import lru_cache

ROWS = 10_000
COLUMNS = ["sku", "parent_sku", "produkt", "marke", "kategorie", "beschreibung", "farbe", "groesse", "geschlecht", "zustand", "preis_eur", "uvp_eur",
           "bestand", "lieferbar", "gewicht_g", "ean", "bild", "shop_url"]
FILE_NAME = "sample-catalog-v2.csv"
CHANGED_FILE_NAME = "sample-catalog-v2-changed.csv"
SHOP = "https://www.nordhang-shop.example"
IMAGES = "https://cdn.nordhang-shop.example/img"
BRANDS = [("Nordwind", "NW"), ("Alpenkraft", "AK"), ("Rivermoor", "RM"), ("Steinbock", "SB"), ("Talwerk", "TW"), ("Fjellro", "FR"),
          ("Hochland & Sohn", "HS"), ("Kiesel", "KI")]
COLORS = ["schwarz", "weiß", "blau", "rot", "grün", "grau", "beige", "orange", "dunkelblau"]
SHOE_SIZES = [str(n) for n in range(38, 47)]
CLOTHES_SIZES = ["XS", "S", "M", "L", "XL", "XXL"]
KIDS_SIZES = ["104", "116", "128", "140", "152"]
TITLE_COLORS = ["schwarz", "weiß", "blau", "rot", "grün", "grau"]  # colors the shipped color vocabulary knows in German
PATTERNS = ["gestreift", "kariert", "Tarnmuster"]
# category path, model names, sizes, price range in euro, weight range in grams, a sentence about material
FAMILIES = [
    ("Schuhe > Laufschuhe", ["Trailrunner", "Waldlauf", "Gipfelsprint", "Flussläufer"], SHOE_SIZES, (69, 189), (240, 360),
     "Obermaterial aus recyceltem Mesh, Sohle aus Gummi mit Profil."),
    ("Schuhe > Wanderschuhe", ["Almgänger", "Kammwanderer", "Hochtour", "Steinpfad"], SHOE_SIZES, (99, 279), (520, 880),
     "Wasserdichtes Leder, durchgenähte Sohle, gepolsterter Schaft."),
    ("Bekleidung > Jacken", ["Regenjacke Böe", "Windjacke Brise", "Daunenjacke Frost", "Softshell Nebel"], CLOTHES_SIZES, (79, 349), (320, 900),
     "Außenstoff aus Polyamid, wasserabweisend, Futter aus Polyester."),
    ("Bekleidung > T-Shirts", ["Basic Tee", "Merino Shirt", "Funktionsshirt Luft"], CLOTHES_SIZES, (19, 89), (120, 220),
     "Gestrickt aus Baumwolle und Merinowolle, angenehm auf der Haut."),
    ("Bekleidung > Kinderjacken", ["Regenjacke Pfütze", "Fleecejacke Bär", "Winterjacke Schneefuchs"], KIDS_SIZES, (35, 119), (220, 520),
     "Außenstoff aus Polyester, reflektierende Details, abnehmbare Kapuze."),
    ("Bekleidung > Hosen", ["Wanderhose Pfad", "Trekkinghose Grat", "Regenhose Tropf"], CLOTHES_SIZES, (49, 189), (300, 620),
     "Strapazierfähiger Stoff mit Stretchanteil, Reißverschlusstaschen."),
    ("Ausrüstung > Rucksäcke", ["Tagesrucksack Wiese", "Trekkingrucksack Berg", "Trailpack Kamm"], ["20 L", "30 L", "45 L"], (59, 259), (650, 1900),
     "Rücken mit Netzpolster, Regenhülle im Boden, höhenverstellbare Trageriemen."),
    ("Ausrüstung > Trinkflaschen", ["Flasche Quelle", "Isoflasche Glut"], ["0,5 L", "0,75 L", "1 L"], (12, 39), (180, 420),
     "Edelstahl, doppelwandig, hält Getränke 12 Stunden warm oder 24 Stunden kalt."),
]
GENDERS = ["Herren", "Damen", "Unisex"]


def _ean13(n: int) -> str:
    """An EAN-13 with a valid check digit, made up: it may by chance belong to a real product."""
    body = f"{409900000000 + n:012d}"
    total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(body))
    return body + str((10 - total % 10) % 10)


def _german(price: float) -> str:
    whole, cents = f"{price:.2f}".split(".")
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    return ".".join([whole, *groups]) + "," + cents


def _slug(text: str) -> str:
    table = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "&": "und", " ": "-", ">": ""})
    return "".join(c for c in text.lower().translate(table) if c.isalnum() or c == "-").strip("-")


def rows(count: int = ROWS, seed: int = 7) -> list[list[str]]:
    rng = random.Random(seed)
    out: list[list[str]] = []
    parent_no = 10_000
    while len(out) < count:
        parent_no += rng.randint(1, 9)
        brand, code = rng.choice(BRANDS)
        category, models, sizes, (lo, hi), (wlo, whi), material = rng.choice(FAMILIES)
        model = rng.choice(models)
        kids = category.endswith("Kinderjacken")
        gender = rng.choice(GENDERS) if category.startswith(("Schuhe", "Bekleidung")) and not kids else "Unisex"
        name = f"{brand} {model}" + ("" if gender == "Unisex" else f" {gender}") + (" Kinder" if kids else "")
        gender_column = "" if gender != "Unisex" and rng.random() < 0.125 else gender  # empty: only the title says Herren or Damen
        if category.startswith("Bekleidung") and rng.random() < 0.2:
            material += f" Optik: {rng.choice(PATTERNS)}."
        parent = f"{code}-{parent_no}"
        base = round(rng.uniform(lo, hi) * 2) / 2 - 0.1  # 89.9, 149.4, ...
        list_price = round(base * rng.choice([1.0, 1.0, 1.0, 1.25]), 2)  # one in four is reduced from a higher list price
        description = f"<p>{name}: {material}</p>" if rng.random() < 0.3 else f"{name}. {material}"
        colors = rng.sample(COLORS, rng.randint(1, 3))
        color_in_title = len(colors) == 1 and colors[0] in TITLE_COLORS and rng.random() < 0.35  # empty color column, "in schwarz" in the title
        title = f"{name} in {colors[0]}" if color_in_title else name
        for color in colors:
            for size in rng.sample(sizes, min(len(sizes), rng.randint(2, 6))):
                if len(out) == count:
                    break
                n = len(out)
                stock = 0 if rng.random() < 0.12 else rng.randint(1, 60)
                out.append([
                    f"{parent}-{_slug(color)[:3].upper()}-{_slug(size).upper()}", parent, title, brand, category,
                    "" if rng.random() < 0.005 else description, "" if color_in_title else color, size, gender_column, "generalüberholt" if rng.random() < 0.03 else "neu",
                    _german(base), _german(list_price), str(stock), "ja" if stock else "nein", str(rng.randint(wlo, whi)),
                    "" if rng.random() < 0.014 else _ean13(n),
                    f"{IMAGES}/{parent.lower()}-{_slug(color)}.jpg", f"{SHOP}/p/{parent.lower()}?farbe={_slug(color)}&groesse={_slug(size)}",
                ])
    return out


@lru_cache(maxsize=1)
def catalog_csv() -> bytes:
    """The sample file, 10,000 rows, semicolon-separated like a German shop export, UTF-8 with a byte order mark so Excel opens it right."""
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(COLUMNS)
    w.writerows(rows())
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")


CHANGED_COLUMNS = [("preis" if c == "preis_eur" else c) for c in COLUMNS if c != "uvp_eur"] + ["material", "lieferzeit_tage"]
MATERIAL_OF = {"Laufschuhe": "Mesh", "Wanderschuhe": "Leder", "Jacken": "Polyamid", "Kinderjacken": "Polyester", "T-Shirts": "Baumwolle", "Hosen": "Nylon",
               "Rucksäcke": "Nylon", "Trinkflaschen": "Edelstahl"}


@lru_cache(maxsize=1)
def changed_catalog_csv() -> bytes:
    """The same shop a month later, to see what the service does when the structure changes: the price column is now called `preis`, `uvp_eur` is gone,
    and two columns are new (`material`, `lieferzeit_tage`). The rows and everything else are the sample's. A mapping made for the first file reads
    `preis_eur` and `uvp_eur`, so this file does not fit it, and the service asks before it matches again."""
    rng = random.Random(11)
    keep = [i for i, c in enumerate(COLUMNS) if c != "uvp_eur"]
    category = COLUMNS.index("kategorie")
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(CHANGED_COLUMNS)
    for row in rows():
        w.writerow([row[i] for i in keep] + [MATERIAL_OF[row[category].split(" > ")[1]], str(rng.randint(1, 5))])
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")

"""Stitch Fortune City OCR frames and export transactions with verified daily totals."""

import argparse
from bisect import bisect_left
from collections import deque
import csv
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
from statistics import median
import sys
import tempfile


DATE = re.compile(r"\d{4}/\d{2}/\d{2}")
AMOUNT = re.compile(r"([+−-]?)\s*\$\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{2}))?")
FIELDS = ("transaction_id", "date", "category", "type", "description", "amount_cents", "original_amount_text", "amount")


@dataclass(frozen=True)
class Row:
    label: str
    amount_cents: int
    y: float
    original_amount_text: str = ""


@dataclass(frozen=True)
class PlacedRow:
    row: Row
    position: float
    edge_distance: float


def read_rows(path, frame_height=382):
    return parse_rows(json.loads(path.read_text(encoding="utf-8")), frame_height)


def parse_rows(observations, frame_height=382):
    labels, amounts, foreign_amounts = [], [], []
    scale = 382 / frame_height
    fraction_fragments = [item for item in observations if re.fullmatch(r"\.\d{2}", item["text"].strip())]
    for observation in observations:
        text = observation["text"].strip()
        center = observation["y"] + observation["height"] / 2
        right_edge = observation["x"] + observation["width"]
        amount = AMOUNT.fullmatch(text.strip(" |"))
        if amount and observation["x"] > 0.56 and right_edge > 0.75:
            sign, whole, fraction = amount.groups()
            if fraction is None:
                fragment = next((item for item in fraction_fragments
                                 if -0.018 < item["x"] - right_edge < 0.06
                                 and abs(item["y"] + item["height"] / 2 - center) < 0.03 * scale), None)
                if fragment is not None:
                    fraction = fragment["text"].strip()[1:]
                    text += f".{fraction}"
            cents = int(whole.replace(",", "")) * 100 + int(fraction or "0")
            amounts.append((center, -cents if sign in ("-", "−") else cents, text))
        elif observation["x"] < 0.55:
            labels.append((center, text))
        elif re.search(r"(?:[$₩¥￥€£₹₽₫฿]|[A-Z]{2,3})\s*\d", text):
            foreign_amounts.append((center, text))

    labels.sort()
    amounts.sort()
    rows = []
    for index, (center, cents, text) in enumerate(amounts):
        if index + 1 < len(amounts) and amounts[index + 1][0] - center < 0.08 * scale:
            # Converted transactions display a secondary original amount above the dollar amount.
            foreign_amounts.append((center, text))
            continue
        nearby = [(y, label) for y, label in labels if abs(y - center) <= 0.065 * scale]
        if nearby:
            original = next((text for y, text in foreign_amounts if 0.012 * scale < center - y < 0.09 * scale), "")
            rows.append(Row(" ".join(label for _, label in nearby), cents, center, original))
            for match in nearby:
                labels.remove(match)
    return rows


def recover_rows(path):
    from PIL import Image, ImageDraw, ImageFont
    from scrape import recognize

    with tempfile.TemporaryDirectory() as directory, Image.open(path) as image:
        padded = Image.new("RGB", (image.width + 48, image.height + 88), "white")
        padded.paste(image, (24, 64))
        # Give Vision an upright reference when clipped rows confuse auto-orientation.
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 25)
        ImageDraw.Draw(padded).text((24, 16), "Fortune City transactions", fill="black", font=font)
        output = Path(directory) / "upright.png"
        padded.save(output)
        recovered = []
        for record in recognize(output):
            top = record["y"] * padded.height - 64
            height = record["height"] * padded.height
            if 0 <= top + height / 2 <= image.height:
                recovered.append({**record,
                                  "x": (record["x"] * padded.width - 24) / image.width,
                                  "y": top / image.height,
                                  "width": record["width"] * padded.width / image.width,
                                  "height": height / image.height})
    return parse_rows(recovered, image.height)


def frame_thumbnail(path):
    from PIL import Image

    with Image.open(path) as image:
        gray = image.convert("L")
    width, height = gray.size
    thumbnail = Image.new("L", (64, height))
    # Exclude the center, where the mirroring pointer can obscure the list.
    thumbnail.paste(gray.crop((0, 0, round(width * 0.45), height)).resize((40, height)), (0, 0))
    thumbnail.paste(gray.crop((round(width * 0.72), 0, width, height)).resize((24, height)), (40, 0))
    return thumbnail


def frame_shift(previous, current, old_rows, new_rows, expected_shift=None):
    from PIL import ImageChops

    if previous.size != current.size:
        raise ValueError("Adjacent frames have different dimensions")
    if previous.tobytes() == current.tobytes():
        return 0
    if len(old_rows) == len(new_rows) >= 2 and all(
        old.label == new.label and old.amount_cents == new.amount_cents and abs(old.y - new.y) < 0.014
        for old, new in zip(old_rows, new_rows)
    ):
        return 0
    width, height = current.size
    if height < 40:
        raise ValueError("Capture is too short to align rows")
    scores = []
    for shift in range(round(height * 0.60) + 1):
        old = previous.crop((0, shift + 6, width, height - 6))
        new = current.crop((0, 6, width, height - shift - 6))
        differences = ImageChops.difference(old, new).tobytes()
        scores.append(sum(differences) / len(differences))
    shift = min(range(len(scores)), key=scores.__getitem__)
    if scores[shift] <= 2.5:
        candidates = [shift]
        for index in sorted(range(len(scores)), key=scores.__getitem__):
            if scores[index] > min(2.5, scores[shift] + 0.8):
                break
            if all(abs(index - candidate) > 4 for candidate in candidates):
                candidates.append(index)
        if len(candidates) == 1:
            return shift if shift > 2 else 0
        evidence = sorted((row_alignment_evidence(old_rows, new_rows, candidate / height), candidate)
                          for candidate in candidates)
        if evidence[-1][0] >= 3 and evidence[-1][0] > evidence[-2][0]:
            return evidence[-1][1] if evidence[-1][1] > 2 else 0
        if expected_shift is not None:
            near = [candidate for score, candidate in evidence if score == evidence[-1][0]
                    and abs(candidate - expected_shift) < max(5, height * 0.035)]
            if len(near) == 1:
                return near[0]
    raise ValueError("Frames could not be aligned reliably. Capture with at least 40% overlap.")


def row_alignment_evidence(previous, current, shift):
    return sum(4 if DATE.fullmatch(old.label) else 1 for old in previous for new in current
               if old.label == new.label and old.amount_cents == new.amount_cents
               and abs(old.y - new.y - shift) < 0.025)


def stitch(folder, repair_missing=False):
    database = folder / "capture.sqlite3"
    if not database.is_file():
        raise ValueError(f"Capture database is missing in {folder}")
    with closing(sqlite3.connect(database)) as db:
        frames = db.execute("SELECT image_file, ocr_file FROM frames ORDER BY frame_number").fetchall()
    if not frames:
        raise ValueError(f"No captured frames in {folder}")

    previous = None
    old_rows = []
    offset = 0
    stitched = []
    positions = []
    recent_shifts = deque(maxlen=8)
    for image_file, ocr_file in frames:
        current = frame_thumbnail(folder / image_file)
        observations = json.loads((folder / ocr_file).read_text(encoding="utf-8"))
        rows = parse_rows(observations, current.height)
        if not rows:
            rows = recover_rows(folder / image_file)
        elif repair_missing:
            missing = [item["y"] + item["height"] / 2 for item in observations
                       if item["x"] < 0.55 and item["confidence"] > 0.7]
            missing = [y for y in missing if 28 < current.height * y < current.height - 28
                       and all(abs(row.y - y) * current.height > 28 for row in rows)]
            if missing:
                recovered = recover_rows(folder / image_file)
                rows.extend(row for row in recovered if any(abs(row.y - y) * current.height < 25 for y in missing)
                            and all(abs(row.y - existing.y) * current.height > 25 for existing in rows))
                rows.sort(key=lambda row: row.y)
        try:
            expected = median(recent_shifts) if len(recent_shifts) >= 3 else None
            shift = frame_shift(previous, current, old_rows, rows, expected) if previous else 0
        except ValueError as error:
            raise ValueError(f"{folder / image_file}: {error}") from error
        if shift > current.height * 0.20:
            recent_shifts.append(shift)
        offset += shift
        previous = current
        old_rows = rows
        height = current.height
        for row in rows:
            position = offset + row.y * height
            placed = PlacedRow(row, position, min(row.y, 1 - row.y))
            index = bisect_left(positions, position - 14)
            if index < len(stitched) and abs(stitched[index].position - position) <= 14:
                if placed.edge_distance > stitched[index].edge_distance:
                    stitched[index] = placed
                    positions[index] = position
            else:
                stitched.insert(index, placed)
                positions.insert(index, position)
    return [item.row for item in stitched]


def transactions(rows, category, kind):
    transactions = []
    day = None
    daily_total = 0
    daily_subtotal = 0
    converted = 0
    first_row = 0
    date_direction = 0
    for row in rows:
        if DATE.fullmatch(row.label):
            if day and (abs(daily_total - daily_subtotal) > (converted + 1) // 2 or len(transactions) == first_row):
                raise ValueError(f"{category} {day}: rows total {daily_total} cents, expected {daily_subtotal} cents")
            next_day = date.fromisoformat(row.label.replace("/", "-"))
            if day:
                movement = (next_day > day) - (next_day < day)
                if movement == 0 or (date_direction and movement != date_direction):
                    raise ValueError(f"{category}: dates changed order at {next_day}")
                date_direction = movement
            day = next_day
            daily_total = 0
            daily_subtotal = row.amount_cents
            converted = 0
            first_row = len(transactions)
        elif day is None:
            raise ValueError(f"{category}: capture must start on a date heading")
        else:
            daily_total += row.amount_cents
            converted += bool(row.original_amount_text)
            transactions.append({
                "date": day.isoformat(), "category": category, "type": kind,
                "description": row.label, "amount_cents": row.amount_cents,
                "original_amount_text": row.original_amount_text,
            })
    if day is None or abs(daily_total - daily_subtotal) > (converted + 1) // 2 or len(transactions) == first_row:
        raise ValueError(f"{category} {day}: last day has incomplete rows or an unmatched subtotal")
    return transactions


def export(output, records):
    if output.exists():
        raise FileExistsError(f"Export folder already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{output.name}-", dir=output.parent) as directory:
        staged = Path(directory) / "export"
        staged.mkdir()
        with closing(sqlite3.connect(staged / "transactions.sqlite3")) as db, db:
            db.execute("""
                CREATE TABLE transactions (
                    transaction_id INTEGER PRIMARY KEY, date TEXT NOT NULL, category TEXT NOT NULL,
                    type TEXT NOT NULL, description TEXT NOT NULL, amount_cents INTEGER NOT NULL,
                    original_amount_text TEXT NOT NULL
                )
            """)
            db.executemany("INSERT INTO transactions VALUES (?, ?, ?, ?, ?, ?, ?)", (
                tuple(record[field] for field in FIELDS[:-1]) for record in records
            ))
        with (staged / "transactions.csv").open("w", encoding="utf-8", newline="") as destination:
            writer = csv.DictWriter(destination, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(records)
        (staged / "transactions.json").write_text(
            json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        staged.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", action="append", nargs=3, required=True,
                        metavar=("TYPE", "CATEGORY", "FOLDER"), help="repeat for each category")
    parser.add_argument("--output", type=Path, required=True, help="new directory for the export files")
    parser.add_argument("--expect-expense-cents", type=int, help="check the total expense amount before exporting")
    parser.add_argument("--expect-income-cents", type=int, help="check the total income amount before exporting")
    parser.add_argument("--expect-count", type=int, help="check the total transaction count before exporting")
    args = parser.parse_args()
    result = []
    categories = set()
    try:
        for kind, category, folder in args.capture:
            if kind not in ("income", "expense") or not category.strip():
                raise ValueError("Supply income or expense and a category name for each capture")
            if (kind, category) in categories:
                raise ValueError(f"Supply one continuous capture per category: {category}")
            categories.add((kind, category))
            result.extend(transactions(stitch(Path(folder)), category, kind))
        for kind, expected in [("expense", args.expect_expense_cents), ("income", args.expect_income_cents)]:
            total = sum(record["amount_cents"] for record in result if record["type"] == kind)
            if expected is not None and total != expected:
                raise ValueError(f"{kind.title()} total is {total} cents, expected {expected} cents")
        if args.expect_count is not None and len(result) != args.expect_count:
            raise ValueError(f"Found {len(result)} transactions, expected {args.expect_count}")
        result.sort(key=lambda record: record["date"])
        for number, record in enumerate(result, start=1):
            record["transaction_id"] = number
            record["amount"] = format(Decimal(record["amount_cents"]) / 100, ".2f")
        export(args.output, result)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1
    print(f"Exported {len(result)} reconciled transactions from {len(categories)} categories to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

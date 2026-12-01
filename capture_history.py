"""Capture every category in Fortune City's all-accounts view through iPhone Mirroring."""

import argparse
from contextlib import closing
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time

from extract import AMOUNT, export, stitch, transactions
from scrape import capture, check_permissions, crop_region, mirror_window_bounds, recognize, swipe


@dataclass(frozen=True)
class Category:
    name: str
    count: int
    total_cents: int

    @property
    def kind(self):
        return "income" if self.name.casefold() == "income" else "expense"


@dataclass(frozen=True)
class Drawer:
    name: str
    box: tuple


def screen_point(bounds, x, y):
    left, top, width, height = bounds
    return round(left + x * width), round(top + y * height)


def observations(pg, bounds, box, path):
    if mirror_window_bounds() != bounds:
        raise RuntimeError("iPhone Mirroring moved or lost focus")
    left, top, right, bottom = box
    region = (*screen_point(bounds, left, top), *screen_point(bounds, right, bottom))
    with pg.screenshot() as screenshot:
        if mirror_window_bounds() != bounds:
            raise RuntimeError("iPhone Mirroring moved or lost focus")
        with crop_region(screenshot, region, pg.size()) as frame:
            frame.save(path)
    return recognize(path)


def category_rows(records):
    rows = []
    for record in records:
        if record["x"] < 0.64 or record["x"] + record["width"] < 0.80:
            continue
        amount = AMOUNT.fullmatch(record["text"].strip())
        if amount is None:
            continue
        y = record["y"] + record["height"] / 2
        aligned = [other for other in records if abs(other["y"] + other["height"] / 2 - y) < 0.022]
        names = [re.sub(r"^\W+", "", other["text"].strip()) for other in aligned if 0.015 < other["x"] < 0.40]
        names = [name for name in names if name]
        counts = [other["text"].replace(",", "").strip() for other in aligned
                  if 0.46 < other["x"] < 0.67 and re.fullmatch(r"[0-9,]+", other["text"].strip())]
        if len(names) == len(counts) == 1 and counts[0].isdigit() and int(counts[0]) > 0:
            sign, whole, fraction = amount.groups()
            cents = int(whole.replace(",", "")) * 100 + int(fraction or "0")
            rows.append((Category(names[0], int(counts[0]), -cents if sign in ("-", "−") else cents), y))
    return rows


def read_summary(pg, bounds, path):
    records = observations(pg, bounds, (0.05, 0.286, 0.96, 0.892), path)
    return [(category, 0.286 + 0.606 * position) for category, position in category_rows(records)]


def read_drawer(pg, bounds, path):
    left, top, right, bottom = (0.022, 0.05, 0.978, 0.892)
    records = observations(pg, bounds, (left, top, right, bottom), path)
    date_tab = next((r for r in records if re.search(r"\bDate\b", r["text"]) and r["x"] > 0.50), None)
    if date_tab is None or not any(re.search(r"\bAmount\b", r["text"]) and abs(r["y"] - date_tab["y"]) < 0.025 for r in records):
        return None
    details = next((r for r in records if r["text"].strip().endswith("Details")
                    and 0.035 < r["y"] - date_tab["y"] < 0.085 and 0.10 < r["x"] < 0.40), None)
    if details is None:
        return None
    name = " ".join(r["text"].strip() for r in records if 0.10 < r["x"] < 0.48
                    and abs(r["y"] - date_tab["y"]) < 0.018)
    x = left + (right - left) * details["x"] - 0.008
    y = top + (bottom - top) * (details["y"] + details["height"] / 2) + 0.023
    if not name or y >= bottom - 0.12:
        raise RuntimeError("Could not locate the transaction rows below the Date drawer")
    return Drawer(name, (x, y, right, bottom))


def click(pg, bounds, x, y):
    if mirror_window_bounds() != bounds:
        raise RuntimeError("iPhone Mirroring moved or lost focus")
    pg.click(*screen_point(bounds, x, y))
    time.sleep(0.7)


def dismiss_drawer(pg, bounds, path):
    if read_drawer(pg, bounds, path) is None:
        return
    click(pg, bounds, 0.49, 0.138)
    if read_drawer(pg, bounds, path) is None:
        return
    click(pg, bounds, 0.044, 0.51)
    if read_drawer(pg, bounds, path) is None:
        return
    click(pg, bounds, 0.103, 0.135)
    click(pg, bounds, 0.102, 0.928)
    if read_drawer(pg, bounds, path) is not None:
        raise RuntimeError("Could not return to the Categories summary")


def scroll_summary(pg, bounds, toward_bottom):
    if mirror_window_bounds() != bounds:
        raise RuntimeError("iPhone Mirroring moved or lost focus")
    x, upper = screen_point(bounds, 0.51, 0.72)
    _, lower = screen_point(bounds, 0.51, 0.84)
    swipe(pg, x, *(lower, upper) if toward_bottom else (upper, lower))
    time.sleep(0.45)


def find_categories(pg, bounds, path, income_cents, expense_cents):
    previous = None
    for _ in range(20):
        visible = [(category, round(position, 2)) for category, position in read_summary(pg, bounds, path)]
        if visible and visible == previous:
            break
        previous = visible
        scroll_summary(pg, bounds, False)
    else:
        raise RuntimeError("Could not reach the top of the all-accounts summary")

    categories = {}
    previous = None
    for _ in range(20):
        visible = [category for category, _ in read_summary(pg, bounds, path)]
        for category in visible:
            if category.name in categories and categories[category.name] != category:
                raise RuntimeError(f"Conflicting summary readings for {category.name}")
            categories[category.name] = category
        if visible and visible == previous:
            break
        previous = visible
        scroll_summary(pg, bounds, True)
    for kind, expected in (("income", income_cents), ("expense", expense_cents)):
        group = [category for category in categories.values() if category.kind == kind]
        total = sum(category.total_cents for category in group)
        tolerance = (len(group) + 1) // 2 if kind == "expense" else 0
        if abs(total - expected) > tolerance:
            raise RuntimeError(f"{kind.title()} categories total {total} cents against the app's {expected} cents")
    return sorted(categories.values(), key=lambda category: category.name)


def open_category(pg, bounds, path, category):
    dismiss_drawer(pg, bounds, path)
    for toward_bottom in (False, True):
        before = None
        for _ in range(20):
            rows = read_summary(pg, bounds, path)
            match = next((y for visible, y in rows if visible == category), None)
            if match is not None and 0.305 < match < 0.875:
                click(pg, bounds, 0.22, match)
                drawer = read_drawer(pg, bounds, path)
                if drawer is None or drawer.name.casefold() != category.name.casefold():
                    raise RuntimeError(f"Could not confirm the {category.name} Date drawer")
                return drawer
            if rows == before:
                break
            before = rows
            scroll_summary(pg, bounds, toward_bottom)
    raise RuntimeError(f"Could not find {category.name} in Categories")


def rewind_drawer(pg, bounds, path, drawer):
    left, top, right, bottom = drawer.box
    x, upper = screen_point(bounds, (left + right) / 2, top + 0.025)
    _, lower = screen_point(bounds, x=left, y=bottom - 0.025)
    previous = []
    unchanged = 0
    for _ in range(80):
        records = observations(pg, bounds, drawer.box, path)
        text = sorted(record["text"] for record in records if record["confidence"] > 0.7
                      and 0.03 < record["y"] < 0.91)
        unchanged = unchanged + 1 if text and text == previous else 0
        if unchanged >= 2:
            return
        previous = text
        if mirror_window_bounds() != bounds:
            raise RuntimeError("iPhone Mirroring moved or lost focus")
        pg.moveTo(x, upper)
        pg.dragTo(x, lower, 0.16, pg.linear, button="left", _pause=False)
        time.sleep(1.15)
    raise RuntimeError(f"Could not reach the top of the {drawer.name} list")


def capture_status(folder):
    database = folder / "capture.sqlite3"
    if not database.is_file():
        raise ValueError(f"Capture database is missing in {folder}")
    with closing(sqlite3.connect(database)) as db:
        return db.execute("SELECT status FROM capture").fetchone()[0]


def validate_category(folder, category, allow_completed_interruption=False):
    status = capture_status(folder)
    if status != "stalled" and (status != "interrupted" or not allow_completed_interruption):
        raise RuntimeError(f"{category.name} did not capture through the end of its list")
    try:
        records, total = reconcile_category(stitch(folder), category)
    except ValueError:
        records, total = reconcile_category(stitch(folder, repair_missing=True), category)
    print(f"Verified {category.name}: {len(records)} transactions, displayed amounts total {total} cents.", flush=True)
    return records


def reconcile_category(rows, category):
    records = transactions(rows, category.name, category.kind)
    if len(records) != category.count:
        raise ValueError(f"{category.name}: {len(records)} captured transactions against {category.count} in the app")
    total = sum(record["amount_cents"] for record in records)
    converted = sum(bool(record["original_amount_text"]) for record in records)
    if abs(total - category.total_cents) > (converted + 1) // 2:
        raise ValueError(f"{category.name}: {total} captured cents against {category.total_cents} in the app")
    return records, total


def write_exports(categories, paths, output, food=None, food_records=()):
    records = list(food_records)
    for category in categories:
        if category != food:
            records.extend(validate_category(paths[category.name], category))
    records.sort(key=lambda record: record["date"])
    for number, record in enumerate(records, start=1):
        record["transaction_id"] = number
        record["amount"] = format(Decimal(record["amount_cents"]) / 100, ".2f")
    export(output, records)
    print(f"Exported {len(records)} transactions to {output}.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--food", type=Path, help="reuse an existing full Food capture")
    parser.add_argument("--output", type=Path, required=True, help="folder for category captures and final exports")
    parser.add_argument("--expect-income-cents", type=int, help="income total shown in the app, in cents")
    parser.add_argument("--expect-expense-cents", type=int, help="expense total shown in the app, in cents")
    parser.add_argument("--export-only", action="store_true", help="verify and export previously captured categories")
    args = parser.parse_args()
    manifest = args.output / "categories.json"
    if not args.export_only and (args.expect_income_cents is None or args.expect_expense_cents is None):
        parser.error("live capture needs --expect-income-cents and --expect-expense-cents")

    if args.export_only:
        categories = [Category(**row) for row in json.loads(manifest.read_text(encoding="utf-8"))]
    else:
        check_permissions(True)
        import pyautogui as pg

        print("Bring the Fortune City Categories screen in iPhone Mirroring to the foreground.", flush=True)
        deadline = time.monotonic() + 90
        bounds = mirror_window_bounds()
        while bounds is None and time.monotonic() < deadline:
            time.sleep(0.25)
            bounds = mirror_window_bounds()
        if bounds is None:
            raise RuntimeError("iPhone Mirroring did not come to the foreground within 90 seconds")
        args.output.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "view.png"
            dismiss_drawer(pg, bounds, path)
            categories = find_categories(pg, bounds, path, args.expect_income_cents, args.expect_expense_cents)
        if manifest.is_file():
            previous = [Category(**row) for row in json.loads(manifest.read_text(encoding="utf-8"))]
            if categories != previous:
                raise ValueError("The app summary differs from this capture folder. Use a new output folder.")
        else:
            manifest.write_text(json.dumps([asdict(category) for category in categories], indent=2) + "\n", encoding="utf-8")
        print(f"App summary verified {len(categories)} categories and {sum(c.count for c in categories)} transactions.", flush=True)

    if not categories:
        raise ValueError("No transaction categories were found")
    food = None
    food_records = ()
    paths = {}
    if args.food:
        food = next((category for category in categories if category.name.casefold() == "food"), None)
        if food is None:
            raise ValueError("The category summary has no Food category to match --food")
        food_records = validate_category(args.food, food, allow_completed_interruption=True)
    with TemporaryDirectory() as scratch:
        path = Path(scratch) / "view.png"
        for index, category in enumerate(categories):
            if category == food:
                continue
            output = args.output / f"category-{index + 1:02d}"
            previous = list(output.glob("run-*/capture.sqlite3"))
            if len(previous) == 1 and capture_status(previous[0].parent) == "stalled":
                paths[category.name] = previous[0].parent
                continue
            if args.export_only:
                raise ValueError(f"Expected one completed capture for {category.name}")
            if previous:
                raise RuntimeError(f"{category.name}: review the existing incomplete capture in {output}")
            drawer = open_category(pg, bounds, path, category)
            rewind_drawer(pg, bounds, path, drawer)
            left, top, right, bottom = drawer.box
            region = (*screen_point(bounds, left, top), *screen_point(bounds, right, bottom))
            print(f"Capturing {category.name} ({category.count} transactions in the app).", flush=True)
            options = argparse.Namespace(max_frames=max(100, 4 * category.count), output=output,
                                         mirror_list=False, region=region, swipe=True,
                                         scroll_clicks=1, settle_seconds=0.28)
            result = capture(options, mirror_bounds=bounds)
            if result:
                return result
            (database,) = output.glob("run-*/capture.sqlite3")
            paths[category.name] = database.parent

    write_exports(categories, paths, args.output / "transactions", food, food_records)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        sys.exit(1)

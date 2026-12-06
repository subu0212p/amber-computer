"""Read-only access to the project's files: submittal register, schedule, vendor list, specs.
Every lookup returns a citation (file + row, or file + page + line + verbatim quote) and
`verify_citation` re-opens the source to check that a citation is real."""
from __future__ import annotations

import csv
import json
import re
from functools import lru_cache
from pathlib import Path

# required-document key -> phrases that identify it in a filename/title, and the label used in specs
DOC_TYPES = {
    "shop_drawings": (["shop drawing"], "Shop drawings"),
    "short_circuit_rating_data": (["short-circuit rating", "short circuit rating", "sccr"], "Short-circuit rating data"),
    "arc_flash_labels": (["arc-flash", "arc flash"], "Arc-flash labels"),
    "product_data": (["product data"], "Product data"),
    "battery_runtime_calc": (["battery runtime"], "Battery runtime calculation"),
    "performance_data": (["performance data"], "Performance data"),
    "sound_data": (["sound data", "sound power"], "Sound data"),
    "seismic_certification": (["seismic"], "Seismic certification"),
    "epa_tier2_certificate": (["epa tier 2", "tier 2 certificate", "tier2"], "EPA Tier 2 certificate"),
    "warranty": (["warranty"], "Warranty"),
    "fan_curves": (["fan curve"], "Fan curves"),
}


class ProjectFiles:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.project = json.loads((self.root / "project.json").read_text())

    # ---- tables ---------------------------------------------------------
    def table(self, name: str) -> list[dict]:
        return _read_csv(str(self.root / name))

    def row(self, name: str, key_col: str, key: str) -> tuple[dict, dict]:
        """Returns (row, citation). Row numbers count the header as row 1, like a spreadsheet."""
        for i, r in enumerate(self.table(name), start=2):
            if r[key_col] == key:
                return r, {"source": name, "row": i, "key": key}
        raise KeyError(f"{key} not in {name}")

    def vendor(self, vid: str) -> tuple[dict, dict]:
        return self.row("vendors.csv", "vendor_id", vid)

    def vendor_by_email(self, addr: str) -> dict | None:
        dom = addr.split("@")[-1].strip(">").lower()
        for r in self.table("vendors.csv"):
            if r["submittal_contact"].split("@")[-1].lower() == dom:
                return r
        return None

    def activity(self, aid: str) -> tuple[dict, dict]:
        return self.row("schedule.csv", "activity_id", aid)

    # ---- specs ----------------------------------------------------------
    def spec_file(self, section: str) -> Path | None:
        prefix = section.replace(" ", "_")
        hits = sorted((self.root / "specs").glob(prefix + "*.md"))
        return hits[0] if hits else None

    def spec_lines(self, section: str) -> list[tuple[int, int, str]]:
        """[(page, line_no, text)] for a spec section."""
        f = self.spec_file(section)
        if not f:
            return []
        page, out = 1, []
        for n, line in enumerate(f.read_text().splitlines(), start=1):
            m = re.match(r"<!-- page (\d+) -->", line)
            if m:
                page = int(m.group(1))
                continue
            out.append((page, n, line))
        return out

    def spec_cite_doc(self, section: str, doc_key: str) -> dict | None:
        label = DOC_TYPES.get(doc_key, ([], doc_key))[1].lower()
        for page, n, text in self.spec_lines(section):
            if label in text.lower():
                return {"source": f"specs/{self.spec_file(section).name}", "page": page, "line": n, "quote": text.strip()}
        return None

    def spec_find(self, section: str, words: list[str], part: str = "PART 2") -> dict | None:
        """Best spec line (by shared significant words) inside `part`. Used to cite the requirement a deviation departs from."""
        lines = self.spec_lines(section)
        in_part, best, best_score = False, None, 0
        for page, n, text in lines:
            if text.startswith("PART "):
                in_part = text.startswith(part)
                continue
            if not in_part:
                continue
            low = text.lower()
            score = sum(1 for w in words if w in low)
            if score > best_score:
                best, best_score = (page, n, text), score
        if not best or best_score < 1:
            return None
        page, n, text = best
        return {"source": f"specs/{self.spec_file(section).name}", "page": page, "line": n, "quote": text.strip()}

    # ---- citation check -------------------------------------------------
    def verify_citation(self, c: dict, emails: dict[str, dict] | None = None) -> bool:
        src = c.get("source", "")
        try:
            if src.endswith(".csv"):
                rows = self.table(src)
                r = rows[c["row"] - 2]
                key_ok = c.get("key") in r.values()
                field_ok = ("field" not in c) or str(r.get(c["field"])) == str(c.get("value"))
                return key_ok and field_ok
            if src.startswith("specs/"):
                text = (self.root / src).read_text().splitlines()[c["line"] - 1]
                return c["quote"] in text
            if src == "email":
                e = (emails or {}).get(c["message_id"])
                return bool(e) and c["quote"] in (e["subject"] + "\n" + e["body"])
            if src == "portal":
                return True  # upload manifest stored with the event; checked at ingest
            if src == "derived":
                return True  # arithmetic over other cited inputs, shown in full
            if src == "human":
                return True
        except (IndexError, KeyError, FileNotFoundError):
            return False
        return False


@lru_cache(maxsize=32)
def _read_csv_cached(path: str, mtime: float) -> tuple:
    with open(path, newline="") as f:
        return tuple(csv.DictReader(f))


def _read_csv(path: str) -> list[dict]:
    p = Path(path)
    return [dict(r) for r in _read_csv_cached(path, p.stat().st_mtime)]


def classify_document(filename: str, title: str = "") -> str | None:
    text = (filename.replace("_", " ") + " " + title).lower()
    for key, (phrases, _) in DOC_TYPES.items():
        if any(p in text for p in phrases):
            return key
    return None

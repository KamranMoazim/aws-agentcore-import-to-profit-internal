"""Turn Bedrock Data Automation custom output into flat, sourced fields.

BDA returns two parallel trees for a document that matched a blueprint:

* ``inference_result``: the values, shaped like the blueprint (objects, arrays of objects).
* ``explainability_info``: the same shape, where every leaf carries ``confidence`` and
  ``geometry`` (page and a bounding box with left, top, width, height as fractions of the page).

We flatten both into one list of fields with a dotted path (``line_items[1].unit_price``).
Every value the system later acts on keeps where it came from, so a reviewer, or the agent on
day 21, can point at the box on the page.

Account numbers are cut to their last four digits here, before anything is stored: the full
number stays only in the source PDF, and payments use the supplier file, never the invoice.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

BLUEPRINT_DIR = Path(__file__).resolve().parent / "blueprints"

# Fields where a wrong read costs money; below this confidence a person checks them.
CRITICAL = ("invoice_number", "po_number", "currency", "total_amount", "incoterm",
            "quantity", "unit_price", "amount", "bank.",
            # packing lists (day 3): what the container plan, the B/L and the VGM are built from
            "packing_list_number", "cartons", "units_per_carton", "net_weight", "gross_weight", "volume",
            "total_cartons", "total_gross_weight", "total_volume",
            # entry summaries (day 8): what the duty is checked and booked from
            "entry_number", "hts_number", "entered_value", "rate", "duty", "mpf", "hmf", "total_duty", "total")
CRITICAL_MIN = 0.80
OTHER_MIN = 0.60
MASKED = ("bank.account_number", "importer_number")


@dataclass(frozen=True)
class BBox:
    left: float
    top: float
    width: float
    height: float

    def as_json(self) -> dict:
        return {"left": self.left, "top": self.top, "width": self.width, "height": self.height}


@dataclass(frozen=True)
class Field:
    path: str
    value: str | None
    confidence: float | None
    page: int | None
    bbox: BBox | None

    @property
    def critical(self) -> bool:
        leaf = self.path.rsplit(".", 1)[-1]
        return any(self.path.startswith(c) if c.endswith(".") else leaf == c or self.path == c
                   for c in CRITICAL)

    @property
    def needs_review(self) -> bool:
        if self.value in (None, ""):
            return False
        if self.confidence is None:
            return True
        return self.confidence < (CRITICAL_MIN if self.critical else OTHER_MIN)


@dataclass(frozen=True)
class Extraction:
    blueprint: str | None
    blueprint_confidence: float | None
    document_class: str | None
    fields: tuple[Field, ...]

    def get(self, path: str) -> str | None:
        for f in self.fields:
            if f.path == path:
                return f.value
        return None

    def field(self, path: str) -> Field | None:
        return next((f for f in self.fields if f.path == path), None)

    def items(self, prefix: str) -> list[dict[str, str | None]]:
        """Rebuild an array of objects: items("line_items") -> [{"quantity": ...}, ...]."""
        rows: dict[int, dict[str, str | None]] = {}
        start = prefix + "["
        for f in self.fields:
            if f.path.startswith(start):
                idx, rest = f.path[len(start):].split("].", 1)
                rows.setdefault(int(idx), {})[rest] = f.value
        return [rows[i] for i in sorted(rows)]

    @property
    def review_paths(self) -> list[str]:
        return [f.path for f in self.fields if f.needs_review]


def load_blueprint(name: str) -> dict:
    return json.loads((BLUEPRINT_DIR / f"{name}.json").read_text())


class NotMatched(ValueError):
    """The document did not match a blueprint, so there is no custom output to read."""


def normalize(result: dict) -> Extraction:
    if "inference_result" not in result:
        raise NotMatched("no inference_result: the document did not match a blueprint")
    explain = (result.get("explainability_info") or [{}])[0]
    fields: list[Field] = []
    _walk(result["inference_result"], explain, "", fields)
    bp = result.get("matched_blueprint") or {}
    return Extraction(
        blueprint=bp.get("name"),
        blueprint_confidence=_num(bp.get("confidence")),
        document_class=(result.get("document_class") or {}).get("type"),
        fields=tuple(fields),
    )


def _walk(value, explain, path: str, out: list[Field]) -> None:
    if isinstance(value, dict):
        for key, sub in value.items():
            _walk(sub, (explain or {}).get(key) if isinstance(explain, dict) else None,
                  f"{path}.{key}" if path else key, out)
    elif isinstance(value, list):
        ex_list = explain if isinstance(explain, list) else []
        for i, sub in enumerate(value):
            _walk(sub, ex_list[i] if i < len(ex_list) else None, f"{path}[{i}]", out)
    else:
        out.append(_leaf(path, value, explain if isinstance(explain, dict) else {}))


def _leaf(path: str, value, explain: dict) -> Field:
    text = None if value is None else str(value).strip()
    if path in MASKED and text:
        digits = "".join(ch for ch in text if ch.isalnum())
        text = "****" + digits[-4:]
    geometry = (explain.get("geometry") or [{}])[0]
    box = geometry.get("boundingBox")
    return Field(
        path=path,
        value=text,
        confidence=_num(explain.get("confidence")),
        page=int(geometry["page"]) if geometry.get("page") is not None else None,
        bbox=BBox(*(float(box[k]) for k in ("left", "top", "width", "height"))) if box else None,
    )


def _num(v) -> float | None:
    return None if v is None else round(float(v), 3)


def custom_output_paths(job_metadata: dict) -> list[tuple[str, str]]:
    """From BDA's job_metadata.json: (status, custom_output_path) for every segment."""
    out = []
    for asset in job_metadata.get("output_metadata", []):
        for seg in asset.get("segment_metadata", []):
            out.append((seg.get("custom_output_status", ""), seg.get("custom_output_path", "")))
    return out

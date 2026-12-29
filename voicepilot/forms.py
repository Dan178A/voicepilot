"""Admission form definitions loaded from JSON or extracted from PDFs (spec §8)."""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pypdf import PdfReader

ValidationKind = Literal["phone", "zip", "yes_no"]

SAMPLE_FORM_PATH: Path = Path(__file__).parent / "forms" / "sample_intake.json"

_BULLETS = "-–—•*·"
_FIELD_MARK = re.compile(r"[_:]+")


@dataclass
class FormField:
    key: str
    label: str
    question: str
    required: bool = True
    validation: ValidationKind | None = None


@dataclass
class FormDefinition:
    form_id: str
    title: str
    fields: list[FormField]


def _default_question(label: str) -> str:
    return f"Could you tell me your {label.lower()}?"


def _parse_field(raw: dict[str, Any]) -> FormField:
    label = str(raw["label"])
    question = raw.get("question") or _default_question(label)
    return FormField(
        key=str(raw["key"]),
        label=label,
        question=str(question),
        required=bool(raw.get("required", True)),
        validation=raw.get("validation"),
    )


def load_form(path: Path) -> FormDefinition:
    """Load a JSON form definition; missing questions get a friendly default."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    fields = [_parse_field(raw) for raw in data.get("fields", [])]
    return FormDefinition(
        form_id=str(data["form_id"]),
        title=str(data["title"]),
        fields=fields,
    )


def _clean_pdf_label(line: str) -> str:
    label = line.strip().lstrip(_BULLETS).strip()
    label = _FIELD_MARK.sub(" ", label)
    return re.sub(r"\s+", " ", label).strip()


def _slugify(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")


def form_from_pdf(data: bytes) -> FormDefinition:
    """Extract form fields from a text-based PDF (labels end in ':' or contain '___')."""
    reader = PdfReader(io.BytesIO(data))
    lines: list[str] = []
    for page in reader.pages:
        text = page.extract_text() or ""
        lines.extend(text.splitlines())
    non_empty = [line.strip() for line in lines if line.strip()]
    if not non_empty:
        raise ValueError("no fields found in pdf")

    title = non_empty[0]
    fields: list[FormField] = []
    seen: set[str] = set()
    for line in non_empty:
        if not (line.endswith(":") or "___" in line):
            continue
        label = _clean_pdf_label(line)
        key = _slugify(label)
        if not label or not key or key in seen:
            continue
        seen.add(key)
        fields.append(FormField(key=key, label=label, question=_default_question(label)))

    if not fields:
        raise ValueError("no fields found in pdf")
    return FormDefinition(form_id="pdf-form", title=title, fields=fields)

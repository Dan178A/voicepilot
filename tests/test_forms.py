import io
import json

import pytest
from pypdf import PdfReader

from voicepilot.forms import (
    SAMPLE_FORM_PATH,
    FormDefinition,
    FormField,
    form_from_pdf,
    load_form,
)


def test_load_sample_intake_json():
    form = load_form(SAMPLE_FORM_PATH)
    assert isinstance(form, FormDefinition)
    assert form.form_id == "home_care_intake"
    assert form.title == "Home Care Intake"
    assert [f.key for f in form.fields][:2] == ["full_name", "date_of_birth"]
    assert [f.key for f in form.fields] == [
        "full_name",
        "date_of_birth",
        "relationship",
        "care_needs",
        "living_situation",
        "urgency",
        "insurance_provider",
    ]
    assert len(form.fields) == 7
    assert all(f.question for f in form.fields)
    assert all(isinstance(f, FormField) for f in form.fields)
    assert {f.key: f.question for f in form.fields} == {
        "full_name": "May I start with your full name?",
        "date_of_birth": "What is your date of birth?",
        "relationship": "Are you calling for yourself or for a family member?",
        "care_needs": "What kind of help does the person need at home?",
        "living_situation": "Do they live alone or with someone?",
        "urgency": "How soon do they need care — right away, this week, or just planning ahead?",
        "insurance_provider": "Do they have health insurance? If so, which provider?",
    }
    assert all(f.required is True for f in form.fields)
    assert all(f.validation is None for f in form.fields)
    assert SAMPLE_FORM_PATH.name == "sample_intake.json"


def test_load_form_defaults_question_and_optional_flags(tmp_path):
    path = tmp_path / "custom.json"
    path.write_text(
        json.dumps(
            {
                "form_id": "custom_intake",
                "title": "Custom Intake",
                "fields": [
                    {"key": "phone", "label": "Phone Number", "validation": "phone"},
                    {
                        "key": "notes",
                        "label": "Notes",
                        "question": "Anything else?",
                        "required": False,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    form = load_form(path)
    assert form.form_id == "custom_intake"
    assert form.title == "Custom Intake"
    assert form.fields == [
        FormField(
            key="phone",
            label="Phone Number",
            question="Could you tell me your phone number?",
            required=True,
            validation="phone",
        ),
        FormField(
            key="notes",
            label="Notes",
            question="Anything else?",
            required=False,
            validation=None,
        ),
    ]


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _tiny_pdf(lines: list[str]) -> bytes:
    ops = ["BT", "/F1 12 Tf", "72 720 Td"]
    for index, line in enumerate(lines):
        if index:
            ops.append("0 -18 Td")
        ops.append(f"({_escape_pdf_text(line)}) Tj")
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1")
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        (
            b"<< /Length "
            + str(len(stream)).encode("ascii")
            + b" >>\nstream\n"
            + stream
            + b"\nendstream"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("ascii")
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n"
    ).encode("ascii")
    return bytes(out)


def test_tiny_pdf_helper_is_readable_by_pypdf():
    data = _tiny_pdf(["Home Care Intake Form", "Patient full name: ______"])
    extracted = PdfReader(io.BytesIO(data)).pages[0].extract_text()
    assert "Home Care Intake Form" in extracted
    assert "Patient full name: ______" in extracted


def test_form_from_pdf_extracts_fields():
    data = _tiny_pdf(
        [
            "Home Care Intake Form",
            "Patient full name: ______",
            "Date of birth: ______",
            "Primary care needs: ______",
        ]
    )
    form = form_from_pdf(data)
    assert form.form_id == "pdf-form"
    assert form.title == "Home Care Intake Form"
    assert [f.key for f in form.fields] == [
        "patient_full_name",
        "date_of_birth",
        "primary_care_needs",
    ]
    assert [f.label for f in form.fields] == [
        "Patient full name",
        "Date of birth",
        "Primary care needs",
    ]
    assert form.fields[1].question == "Could you tell me your date of birth?"
    assert form.fields[0].question == "Could you tell me your patient full name?"
    assert all(f.required is True for f in form.fields)
    assert all(f.validation is None for f in form.fields)


def test_form_from_pdf_cleans_bullets_and_colon_lines():
    data = _tiny_pdf(
        [
            "Client Intake",
            "- Phone number: __________",
            "* Date of birth:",
            "Primary care needs:",
            "Notes ___",
            "Please answer every question.",
        ]
    )
    form = form_from_pdf(data)
    assert form.title == "Client Intake"
    assert [f.key for f in form.fields] == [
        "phone_number",
        "date_of_birth",
        "primary_care_needs",
        "notes",
    ]
    assert [f.question for f in form.fields] == [
        "Could you tell me your phone number?",
        "Could you tell me your date of birth?",
        "Could you tell me your primary care needs?",
        "Could you tell me your notes?",
    ]


def test_form_from_pdf_without_fields_raises():
    with pytest.raises(ValueError, match="no fields found in pdf"):
        form_from_pdf(_tiny_pdf(["Just a title", "no labels here"]))


def test_form_from_pdf_blank_document_raises():
    with pytest.raises(ValueError, match="no fields found in pdf"):
        form_from_pdf(_tiny_pdf(["", "   ", ""]))

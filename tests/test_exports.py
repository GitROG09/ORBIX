import json
from datetime import timedelta

import pymupdf

from orbix.catalog import load_catalog, load_demo_profile
from orbix.domain import BusinessFact, BusinessProfile, current_assessment_date
from orbix.dossier import build_dossier
from orbix.exports import (
    dossier_json_bytes,
    dossier_pdf_bytes,
    synthetic_document_pdf,
    synthetic_document_types,
)


def test_empty_catalogue_exports_explicit_unresolved_decision_pack():
    dossier = build_dossier(BusinessProfile(profile_id="test"), [], [])

    json_bytes = dossier_json_bytes(dossier)
    pdf_bytes = dossier_pdf_bytes(dossier)
    pdf = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    text = "\n".join(page.get_text() for page in pdf)

    assert b'"pathway_status"' in json_bytes
    assert "NOT A GOVERNMENT APPROVAL" in text
    assert "No real regulatory rules are active" in text


def test_all_synthetic_sample_documents_are_visibly_labelled():
    documents = synthetic_document_types()

    assert len(documents) == 8
    for document_type, _ in documents:
        pdf = pymupdf.open(
            stream=synthetic_document_pdf(document_type),
            filetype="pdf",
        )
        text = "\n".join(page.get_text() for page in pdf)
        assert "SYNTHETIC TEST EVIDENCE" in text
        assert "not authentic" in text.lower()


def test_future_assessment_date_and_warning_are_in_decision_pack_exports():
    future_date = current_assessment_date() + timedelta(days=30)
    dossier = build_dossier(
        BusinessProfile(profile_id="test"),
        [],
        [],
        assessment_date=future_date,
    )

    json_bytes = dossier_json_bytes(dossier)
    pdf = pymupdf.open(
        stream=dossier_pdf_bytes(dossier),
        filetype="pdf",
    )
    text = "\n".join(page.get_text() for page in pdf)

    data = json.loads(json_bytes)
    assert data["assessment_date"] == future_date.isoformat()
    assert data["assessment_type"] == "future_simulation"
    assert future_date.isoformat() in text
    assert "does not predict future legislation" in text


def test_mock_application_identity_is_not_inferred_without_confirmation():
    profile = BusinessProfile(
        profile_id="synthetic",
        business_name="Synthetic Example LLP",
        is_synthetic=True,
    )

    dossier = build_dossier(profile, [], [])

    assert dossier.synthetic_profile
    assert dossier.confirmed_facts == {}
    assert dossier.pathway_status.startswith("Unresolved")


def test_verified_document_checklist_and_source_sections_are_in_pdf_export():
    rules, sources = load_catalog()
    dossier = build_dossier(load_demo_profile(), rules, sources)
    pdf = pymupdf.open(
        stream=dossier_pdf_bytes(dossier),
        filetype="pdf",
    )
    text = "\n".join(page.get_text() for page in pdf)

    assert "Document checklist" in text
    assert "Completed and signed Form B application" in text
    assert "unresolved" in text
    assert "Schedule 2 Annexure 2" in text


def test_export_distinguishes_confirmed_synthetic_scenario_inputs():
    profile = BusinessProfile(profile_id="demo", is_synthetic=True, facts={
        "business_name": BusinessFact(
            field_id="business_name", value="Synthetic Example", status="confirmed",
            source_type="synthetic_demo",
        ),
    })
    dossier = build_dossier(profile, [], [])
    data = json.loads(dossier_json_bytes(dossier))
    assert data["confirmed_synthetic_facts"] == {"business_name": "Synthetic Example"}
    pdf = pymupdf.open(stream=dossier_pdf_bytes(dossier), filetype="pdf")
    text = "\n".join(page.get_text() for page in pdf)
    assert "Confirmed synthetic scenario inputs" in text
    assert "Synthetic Example" in text

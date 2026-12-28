from __future__ import annotations

import io
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from orbix.dossier import ReadinessDossier, TEST_FIXTURE_WARNING
from orbix.domain import assessment_type_label


_SYNTHETIC_DOCUMENTS = {
    "premises_proof": (
        "Synthetic premises evidence",
        [
            "Business: Sahyadri Foods Manufacturing LLP (fictional)",
            "Premises: DEMO ONLY, Example Industrial Lane, Pune, Maharashtra",
            "Document status: incomplete sample; not a lease, sale deed, or utility bill.",
        ],
    ),
    "layout_plan": (
        "Synthetic layout-plan sample",
        [
            "Manufacturing area: 12 m × 8 m (illustrative only)",
            "Zones: receiving, processing, packing, and storage (not to scale)",
            "Document status: synthetic sketch text; not an approved facility plan.",
        ],
    ),
    "machinery_list": (
        "Synthetic machinery-list sample",
        [
            "Demo mixer: 1 unit; capacity not verified",
            "Demo oven: 1 unit; capacity not verified",
            "Document status: illustrative list; not an engineering specification.",
        ],
    ),
    "food_category_declaration": (
        "Synthetic product-description sample",
        [
            "Product description: packaged cereal-based snack (fictional)",
            "Food category: NOT DETERMINED",
            "Document status: deliberately requires classification review.",
        ],
    ),
    "water_analysis": (
        "Synthetic water-report sample",
        [
            "Sample ID: DEMO-NOT-A-REAL-LAB-SAMPLE",
            "Test results: intentionally omitted",
            "Document status: not a laboratory report and not evidence of water quality.",
        ],
    ),
    "constitution": (
        "Synthetic constitution-document sample",
        [
            "Entity type: Limited Liability Partnership (fictional)",
            "Partner names and registration identifiers: intentionally omitted",
            "Document status: not an LLP agreement or government record.",
        ],
    ),
    "incomplete": (
        "Synthetic incomplete document sample",
        [
            "Business name: Sahyadri Foods Manufacturing LLP (fictional)",
            "Premises address: [MISSING]",
            "Signature/date: [MISSING]",
            "Document status: intentionally incomplete test evidence.",
        ],
    ),
    "conflicting": (
        "Synthetic conflicting document sample",
        [
            "Business name: Sahyadri Foods Manufacturing LLP (fictional)",
            "Premises address: DEMO ONLY, Example Road, Nashik, Maharashtra",
            "Conflict: the synthetic profile states Pune, Maharashtra.",
            "Document status: intentionally conflicting test evidence.",
        ],
    ),
}


def dossier_json_bytes(dossier: ReadinessDossier) -> bytes:
    return dossier.model_dump_json(indent=2).encode("utf-8")


def dossier_pdf_bytes(dossier: ReadinessDossier) -> bytes:
    output = io.BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=20 * mm,
        bottomMargin=18 * mm,
        title="ORBIX Regulatory Readiness Decision Pack",
        author="ORBIX",
    )
    styles = getSampleStyleSheet()
    styles.add(
        ParagraphStyle(
            name="OrbixTitle",
            parent=styles["Title"],
            textColor=colors.HexColor("#0B2545"),
            alignment=TA_CENTER,
            spaceAfter=12,
        )
    )
    styles.add(
        ParagraphStyle(
            name="OrbixSection",
            parent=styles["Heading2"],
            textColor=colors.HexColor("#087E8B"),
            spaceBefore=12,
            spaceAfter=6,
        )
    )
    body = styles["BodyText"]
    body.leading = 14
    story = [
        Paragraph("ORBIX · Regulatory Readiness Decision Pack", styles["OrbixTitle"]),
        Paragraph(
            "DEMONSTRATION AID — NOT A GOVERNMENT APPROVAL OR LEGAL CERTIFICATION",
            styles["Heading3"],
        ),
        Paragraph(
            f"Business (profile label): {_text(dossier.business_name or 'Not provided')}",
            body,
        ),
        Paragraph(f"Journey: {_text(dossier.journey)}", body),
        Paragraph(f"Profile version: {dossier.profile_version}", body),
        Paragraph(f"Generated: {dossier.generated_at.isoformat()}", body),
        Paragraph(
            f"Assessment: {assessment_type_label(dossier.assessment_type)} · "
            f"{dossier.assessment_date.isoformat()}",
            body,
        ),
        Paragraph(f"Pathway status: {_text(dossier.pathway_status)}", body),
    ]
    if TEST_FIXTURE_WARNING in dossier.limitations:
        story.insert(1, Paragraph(_text(TEST_FIXTURE_WARNING), styles["Heading3"]))
    if dossier.assessment_warning:
        story.append(Paragraph(_text(dossier.assessment_warning), styles["Heading3"]))
    if dossier.synthetic_profile:
        story.append(Paragraph("Synthetic demonstration profile", styles["Heading3"]))

    story.extend(
        [
            Paragraph("Confirmed facts", styles["OrbixSection"]),
            _key_value_table(
                [
                    (field, str(value))
                    for field, value in dossier.confirmed_facts.items()
                    if field not in dossier.confirmed_synthetic_facts
                ]
                or [("None", "No other confirmed business facts are available.")],
            ),
            Paragraph("Confirmed synthetic scenario inputs", styles["OrbixSection"]),
            _key_value_table(
                [
                    (field, str(value))
                    for field, value in dossier.confirmed_synthetic_facts.items()
                ]
                or [("None", "No synthetic inputs have been confirmed.")],
            ),
            Paragraph("Missing or unconfirmed facts", styles["OrbixSection"]),
            *_bullet_list(dossier.missing_or_unconfirmed_facts, body),
            Paragraph("Requirement findings", styles["OrbixSection"]),
        ]
    )
    if dossier.requirements:
        for finding in dossier.requirements:
            story.append(
                Paragraph(
                    f"<b>{_text(finding.requirement_id)} · {_text(finding.status.value)}</b>",
                    body,
                )
            )
            story.append(Paragraph(_text(finding.description), body))
            story.extend(_bullet_list(finding.reasons, body))
            story.append(
                Paragraph(
                    "Sources: " + _text(", ".join(finding.source_ids) or "None"),
                    body,
                )
            )
            story.append(Spacer(1, 4))
    else:
        story.append(
            Paragraph(
                "No real regulatory rules are active. No regulatory pathway was determined.",
                body,
            )
        )

    story.extend(
        [
            Paragraph("Document checklist", styles["OrbixSection"]),
        ]
    )
    if dossier.document_checklist:
        for item in dossier.document_checklist:
            detail = (
                f"<b>{_text(item.description)} · "
                f"{_text(item.applicability.value)}</b>"
            )
            story.append(Paragraph(detail, body))
            story.append(Paragraph(
                "Evidence: " + _text(item.evidence_status.value)
                + ("; links: " + _text(", ".join(
                    f"{link.evidence_id} ({link.status}, {link.provenance})"
                    for link in item.evidence_links
                )) if item.evidence_links else ""),
                body,
            ))
            if item.condition:
                story.append(Paragraph(_text(item.condition), body))
            story.append(
                Paragraph(
                    "Source: "
                    + _text(
                        "; ".join(
                            f"{source_id}: {section}"
                            for source_id, section in item.source_sections.items()
                        )
                        or ", ".join(item.source_ids)
                        or "None recorded"
                    ),
                    body,
                )
            )
    else:
        story.append(Paragraph("No document requirements are recorded.", body))

    story.extend(
        [
            Paragraph("Evidence inventory", styles["OrbixSection"]),
            _key_value_table(
                [
                    (
                        str(item.get("display_name", "Untitled")),
                        f"{item.get('status', 'unknown')} · {item.get('size_bytes', 0)} bytes",
                    )
                    for item in dossier.evidence_inventory
                ]
                or [("None", "No evidence has been uploaded.")],
            ),
            Paragraph("Missing documents", styles["OrbixSection"]),
            *_bullet_list(dossier.missing_documents, body),
            Paragraph("Documents pending review", styles["OrbixSection"]),
            *_bullet_list(dossier.pending_documents, body),
            Paragraph("Source register", styles["OrbixSection"]),
        ]
    )
    for source in dossier.sources:
        story.append(
            Paragraph(
                f"<b>{_text(source.source_id)} · {_text(source.title)} · "
                f"{_text(source.verification_status.value)}</b>",
                body,
            )
        )
        story.append(
            Paragraph(
                _text(source.relevant_section or source.verification_notes or "No section recorded."),
                body,
            )
        )
    story.extend(
        [
            Paragraph("Clarification and human review", styles["OrbixSection"]),
            *_bullet_list(
                [
                    str(item.get("title", item.get("description", "Review issue")))
                    for item in dossier.clarification_issues
                ],
                body,
            ),
            Paragraph("Limitations", styles["OrbixSection"]),
            *_bullet_list(dossier.limitations, body),
        ]
    )
    document.build(story, onFirstPage=_page_footer, onLaterPages=_page_footer)
    return output.getvalue()


def synthetic_document_pdf(document_type: str) -> bytes:
    try:
        title, lines = _SYNTHETIC_DOCUMENTS[document_type]
    except KeyError as error:
        raise ValueError(f"Unknown synthetic document type: {document_type}") from error
    output = io.BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        rightMargin=20 * mm,
        leftMargin=20 * mm,
        topMargin=28 * mm,
        bottomMargin=22 * mm,
        title=title,
    )
    styles = getSampleStyleSheet()
    story = [
        Paragraph(
            "SYNTHETIC TEST EVIDENCE — NOT A GOVERNMENT RECORD",
            ParagraphStyle(
                name="SyntheticBanner",
                parent=styles["Heading2"],
                textColor=colors.HexColor("#A61B1B"),
                alignment=TA_CENTER,
                spaceAfter=20,
            ),
        ),
        Paragraph(_text(title), styles["Title"]),
        Spacer(1, 16),
    ]
    for line in lines:
        story.append(Paragraph("• " + _text(line), styles["BodyText"]))
        story.append(Spacer(1, 8))
    story.append(
        Paragraph(
            "This file is generated for ORBIX workflow testing only. It is not authentic, legally valid, or issued by any authority.",
            styles["Italic"],
        )
    )
    document.build(story, onFirstPage=_page_footer, onLaterPages=_page_footer)
    return output.getvalue()


def synthetic_document_types() -> list[tuple[str, str]]:
    return [(key, value[0]) for key, value in _SYNTHETIC_DOCUMENTS.items()]


def _key_value_table(rows: list[tuple[str, str]]) -> Table:
    table = Table(
        [
            [Paragraph(_text(key), getSampleStyleSheet()["BodyText"]),
             Paragraph(_text(value), getSampleStyleSheet()["BodyText"])]
            for key, value in rows
        ],
        colWidths=[55 * mm, 110 * mm],
        repeatRows=0,
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#EAF3F8")),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#B7C7D3")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return table


def _bullet_list(items: list[str], style) -> list:
    if not items:
        return [Paragraph("None recorded.", style)]
    return [
        Paragraph("• " + _text(item), style)
        for item in items
    ]


def _text(value: object) -> str:
    return escape(str(value)).replace("\n", "<br/>")


def _page_footer(canvas, document) -> None:
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.HexColor("#5F6F7F"))
    canvas.drawString(18 * mm, 10 * mm, "ORBIX · Demonstration readiness aid")
    canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Page {document.page}")
    canvas.restoreState()

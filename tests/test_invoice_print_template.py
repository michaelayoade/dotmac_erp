from types import SimpleNamespace

from app.templates import templates


def _render_invoice_print_logo_snippet(**context) -> str:
    snippet = """
{% set brand_name_value = brand.name if brand is defined and brand and brand.name else title %}
{% set document_logo_fallback_url = (org_branding.report_logo_url if org_branding is defined and org_branding and org_branding.report_logo_url else (brand.logo_url if brand is defined and brand and brand.logo_url else "")) %}
{% set org_display_name = organization.legal_name if organization and organization.legal_name else (organization.name if organization and organization.name else brand_name_value) %}
{% set invoice_logo_url = print_logo_url or document_logo_fallback_url %}
{% if invoice_logo_url %}
<img src="{{ invoice_logo_url }}" alt="{{ org_display_name }} logo" class="print-company-logo">
{% else %}
<div class="print-company-name">{{ org_display_name }}</div>
{% endif %}
"""
    wrapped = "{% autoescape true %}" + snippet + "{% endautoescape %}"
    return templates.env.from_string(wrapped).render(**context)


def test_invoice_print_logo_falls_back_to_document_logo_url():
    html = _render_invoice_print_logo_snippet(
        print_logo_url=None,
        brand=SimpleNamespace(name="Dotmac", logo_url="/static/brand-logo.svg"),
        org_branding=SimpleNamespace(report_logo_url="/files/branding/report-logo.png"),
        organization=SimpleNamespace(legal_name="Dotmac Technologies Ltd"),
        title="AR Invoice",
    )

    assert 'src="/files/branding/report-logo.png"' in html
    assert "Dotmac Technologies Ltd logo" in html
    assert "print-company-name" not in html


def test_invoice_print_logo_uses_print_logo_url_when_present():
    html = _render_invoice_print_logo_snippet(
        print_logo_url="/files/branding/invoice-print-logo.png",
        brand=SimpleNamespace(name="Dotmac", logo_url="/static/brand-logo.svg"),
        org_branding=SimpleNamespace(report_logo_url="/files/branding/report-logo.png"),
        organization=SimpleNamespace(legal_name="Dotmac Technologies Ltd"),
        title="AR Invoice",
    )

    assert 'src="/files/branding/invoice-print-logo.png"' in html
    assert 'src="/files/branding/report-logo.png"' not in html


def test_shared_print_sheet_supports_purchase_orders():
    html = templates.env.get_template(
        "finance/partials/_document_print_sheet.html"
    ).render(
        print_document=SimpleNamespace(
            po_number="PO-2026-12-0001",
            po_date="01/12/2026",
            expected_delivery_date="02/12/2026",
            currency_code="NGN",
            subtotal="901,000.00",
            tax_amount="0.00",
            total_amount="901,000.00",
            terms_and_conditions="Supply and installation",
        ),
        print_document_type="purchase_order",
        print_party=SimpleNamespace(
            supplier_name="Bsonz-Technology",
            supplier_code="SUP-001",
            email="supplier@example.com",
            phone="09000000000",
        ),
        print_lines=[],
        print_logo_url="/files/branding/report-logo.png",
        print_org_name="Dotmac Technologies Ltd",
        print_org_address="Abuja",
        print_org_phone="+234 800 000 0000",
    )

    assert 'class="invoice-print-sheet"' in html
    assert "PO-2026-12-0001" in html
    assert "Bsonz-Technology" in html
    assert "print-summary-section" in html


def test_shared_print_sheet_shows_supplier_invoice_currency():
    html = templates.env.get_template(
        "finance/partials/_document_print_sheet.html"
    ).render(
        print_document=SimpleNamespace(
            invoice_number="AP-2026-12-0001",
            invoice_date="01/12/2026",
            due_date="31/12/2026",
            currency_code="NGN",
            subtotal="1,000.00",
            tax_amount="0.00",
            total_amount="1,000.00",
            amount_paid="0.00",
            balance="1,000.00",
        ),
        print_document_type="supplier_invoice",
        print_party=SimpleNamespace(supplier_name="Example Supplier"),
        print_lines=[],
        print_logo_url="",
        print_org_name="Dotmac Technologies Ltd",
        print_org_address="",
        print_org_phone="",
    )

    assert "Currency: NGN" in html

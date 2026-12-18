from pathlib import Path

ROOT = Path(__file__).parent
FIXTURE_TEXT = """Title: DataForge S4 Fixture

Heading A
ORDER-A
Vietnamese: Dữ liệu thử nghiệm – Hà Nội.
Japanese: 日本語のデータ検証テスト。

Heading B
ORDER-B

Table:
Key | Value
alpha | một
beta | 二

ORDER-C
"""


def build() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / "simple.txt").write_text(FIXTURE_TEXT, encoding="utf-8")
    (ROOT / "simple.html").write_text(
        """<!doctype html>
<html><head><meta charset="utf-8"><title>DataForge S4 Fixture</title></head>
<body>
<h1>Title: DataForge S4 Fixture</h1>
<h2>Heading A</h2><p>ORDER-A</p>
<p>Vietnamese: Dữ liệu thử nghiệm – Hà Nội.</p>
<p>Japanese: 日本語のデータ検証テスト。</p>
<h2>Heading B</h2><p>ORDER-B</p>
<table><tr><th>Key</th><th>Value</th></tr><tr><td>alpha</td><td>một</td></tr>
<tr><td>beta</td><td>二</td></tr></table>
<p>ORDER-C</p>
</body></html>
""",
        encoding="utf-8",
    )

    from docx import Document

    document = Document()
    document.add_heading("Title: DataForge S4 Fixture", level=1)
    document.add_heading("Heading A", level=2)
    document.add_paragraph("ORDER-A")
    document.add_paragraph("Vietnamese: Dữ liệu thử nghiệm – Hà Nội.")
    document.add_paragraph("Japanese: 日本語のデータ検証テスト。")
    document.add_heading("Heading B", level=2)
    document.add_paragraph("ORDER-B")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Key"
    table.rows[0].cells[1].text = "Value"
    for key, value in (("alpha", "một"), ("beta", "二")):
        cells = table.add_row().cells
        cells[0].text = key
        cells[1].text = value
    document.add_paragraph("ORDER-C")
    document.save(ROOT / "simple.docx")

    from reportlab.pdfgen import canvas

    pdf = canvas.Canvas(str(ROOT / "simple.pdf"), pagesize=(612, 792), pageCompression=0)
    pdf.setTitle("DataForge S4 Fixture")
    pdf.setFont("Helvetica", 14)
    pdf.drawString(72, 720, "Title: DataForge S4 Fixture")
    pdf.drawString(72, 700, "PAGE-ONE")
    pdf.drawString(72, 680, "Heading A")
    pdf.drawString(72, 660, "ORDER-A")
    pdf.drawString(72, 640, "ORDER-B")
    pdf.drawString(72, 600, "Table: Key | Value")
    pdf.drawString(72, 580, "alpha | mot")
    pdf.drawString(72, 560, "beta | two")
    pdf.showPage()
    pdf.setFont("Helvetica", 14)
    pdf.drawString(72, 720, "PAGE-TWO")
    pdf.drawString(72, 680, "Heading B")
    pdf.drawString(72, 660, "ORDER-C")
    pdf.save()

    (ROOT / "malformed.pdf").write_bytes(b"%PDF-1.4\nDataForge malformed fixture\n")


if __name__ == "__main__":
    build()

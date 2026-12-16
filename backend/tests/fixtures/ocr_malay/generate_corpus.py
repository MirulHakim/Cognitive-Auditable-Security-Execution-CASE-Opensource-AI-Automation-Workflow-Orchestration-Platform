"""Render the Malay OCR corpus from real official Malay document wording.

The text is real Malay prose of the kind found in Malaysian office documents.
The images are *rendered scans*, not photographs of paper: each page is drawn
with a normal Windows font, then given the effects of a flatbed scan (small
skew, sensor noise, paper tint, a soft shadow, JPEG compression). They are a
stand-in for real scans, not a substitute for them.

Run from `backend/`:

    ./.venv/Scripts/python.exe -B tests/fixtures/ocr_malay/generate_corpus.py

The run is deterministic (fixed seed), so regenerating gives the same images.
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont
import numpy as np

HERE = Path(__file__).resolve().parent
IMAGES = HERE / "images"
TRUTH = HERE / "truth"

FONTS = {
    "times": "C:/Windows/Fonts/times.ttf",
    "times-bold": "C:/Windows/Fonts/timesbd.ttf",
    "arial": "C:/Windows/Fonts/arial.ttf",
    "arial-bold": "C:/Windows/Fonts/arialbd.ttf",
    "calibri": "C:/Windows/Fonts/calibri.ttf",
    "calibri-bold": "C:/Windows/Fonts/calibrib.ttf",
}

DOCUMENTS: list[dict] = [
    {
        "name": "surat_permohonan_cuti",
        "title": "TAMAN PERINDUSTRIAN BUKIT RAJA SDN. BHD.",
        "font": "times",
        "dpi": 200,
        "angle": 0.4,
        "quality": 72,
        "noise": 3.0,
        "blur": 0.3,
        "shadow": 0.0,
        "lines": [
            "No. 12, Jalan Perusahaan 3, Taman Perindustrian Bukit Raja,",
            "41050 Klang, Selangor Darul Ehsan.",
            "Telefon: 03-3345 7788   Faks: 03-3345 7799",
            "",
            "Ruj. Kami: TPR/HR/2026/0412",
            "Tarikh: 14 Disember 2026",
            "",
            "Pengurus Sumber Manusia",
            "Taman Perindustrian Bukit Raja Sdn. Bhd.",
            "",
            "Tuan,",
            "",
            "PERMOHONAN CUTI REHAT TAHUN 2026",
            "",
            "Dengan hormatnya saya merujuk perkara di atas.",
            "",
            "Saya, Ahmad Faizal bin Ismail, No. Kad Pengenalan 880412-10-5527,",
            "Pegawai Pentadbiran, ingin memohon cuti rehat selama tiga hari mulai",
            "21 Disember 2026 hingga 23 Disember 2026.",
            "",
            "Cuti ini bertujuan untuk urusan keluarga di Ipoh, Perak. Segala tugas",
            "saya akan diserahkan kepada Puan Siti Nurhaliza binti Hassan sebelum",
            "saya bercuti.",
            "",
            "Bersama surat ini disertakan borang permohonan cuti yang telah",
            "disahkan oleh ketua jabatan.",
            "",
            "Sekian, terima kasih.",
            "",
            "Yang benar,",
            "",
            "(AHMAD FAIZAL BIN ISMAIL)",
            "Pegawai Pentadbiran",
        ],
    },
    {
        "name": "notis_mesyuarat",
        "title": "NOTIS MESYUARAT AGUNG TAHUNAN",
        "font": "arial",
        "dpi": 200,
        "angle": -0.6,
        "quality": 70,
        "noise": 4.0,
        "blur": 0.4,
        "shadow": 0.06,
        "lines": [
            "KOPERASI PEKERJA MAJU BERSAMA BERHAD",
            "",
            "Kepada semua ahli,",
            "",
            "Adalah dimaklumkan bahawa Mesyuarat Agung Tahunan kali ke-27 akan",
            "diadakan seperti butiran berikut:",
            "",
            "Tarikh        : 20 Disember 2026 (Sabtu)",
            "Masa          : 9.00 pagi hingga 12.30 tengah hari",
            "Tempat        : Dewan Serbaguna, Blok B, Tingkat 2",
            "Agenda        :",
            "1. Ucapan Pengerusi",
            "2. Pengesahan minit mesyuarat lalu",
            "3. Pembentangan laporan kewangan",
            "4. Pemilihan ahli jawatankuasa baharu",
            "5. Hal-hal lain",
            "",
            "Ahli yang tidak dapat hadir boleh melantik wakil dengan menyerahkan",
            "surat kuasa bertulis sebelum 18 Disember 2026.",
            "",
            "Kehadiran tuan-tuan dan puan-puan amatlah dihargai.",
            "",
            "Sekian, terima kasih.",
            "",
            "Setiausaha,",
            "NUR AINA BINTI ZULKIFLI",
        ],
    },
    {
        "name": "borang_permohonan",
        "title": "BORANG PERMOHONAN PINJAMAN PERALATAN",
        "font": "calibri",
        "dpi": 200,
        "angle": 0.9,
        "quality": 75,
        "noise": 3.0,
        "blur": 0.35,
        "shadow": 0.0,
        "lines": [
            "Jabatan Teknologi Maklumat dan Komunikasi",
            "",
            "BAHAGIAN A: MAKLUMAT PEMOHON",
            "Nama Penuh        : Muhammad Haziq bin Roslan",
            "No. Kad Pengenalan: 910528-14-6031",
            "Jawatan           : Juruteknik Rangkaian",
            "Bahagian          : Operasi dan Sokongan",
            "No. Telefon       : 012-778 4420",
            "E-mel             : haziq.roslan@jtmk.gov.my",
            "",
            "BAHAGIAN B: BUTIRAN PERALATAN",
            "Jenis Peralatan   : Komputer riba",
            "Model             : Lenovo ThinkPad T14",
            "No. Siri          : PF3XK92L",
            "Tarikh Diperlukan : 18 Disember 2026",
            "Tempoh Pinjaman   : 14 hari",
            "Tujuan            : Tugasan luar pejabat di Kota Kinabalu",
            "",
            "BAHAGIAN C: PENGESAHAN",
            "Saya mengaku bahawa semua maklumat di atas adalah benar dan saya",
            "akan bertanggungjawab terhadap keselamatan peralatan tersebut.",
            "",
            "Tandatangan Pemohon: ____________________",
            "Tarikh             : 15 Disember 2026",
            "",
            "Untuk Kegunaan Pejabat:",
            "Diluluskan oleh    : Noraini binti Yusof",
            "Jawatan            : Ketua Bahagian Operasi",
        ],
    },
    {
        "name": "resit_bayaran",
        "title": "RESIT RASMI",
        "font": "arial",
        "dpi": 200,
        "angle": 0.2,
        "quality": 68,
        "noise": 5.0,
        "blur": 0.45,
        "shadow": 0.12,
        "lines": [
            "SYARIKAT BEKALAN AIR BERSIH SDN. BHD.",
            "",
            "No. Resit   : RB-2026-004318",
            "Tarikh      : 12 Disember 2026",
            "No. Akaun   : 2200 4471 8890",
            "Nama        : Restoran Selera Kampung",
            "",
            "Butiran                              Amaun",
            "Bil air bulan November 2026          RM   428.50",
            "Caj pentadbiran                      RM    15.00",
            "Pelepasan cukai perkhidmatan         RM   -12.75",
            "Jumlah Perlu Dibayar                 RM   430.75",
            "",
            "Telah diterima bayaran melalui pindahan bank.",
            "Kaedah bayaran : FPX Maybank2u",
            "No. Rujukan    : 7741930265",
            "Masa           : 3.42 petang",
            "",
            "Terima kasih kerana membayar bil tepat pada masanya.",
        ],
    },
    {
        "name": "laporan_kejadian",
        "title": "LAPORAN KEJADIAN KECURIAN",
        "font": "times",
        "dpi": 200,
        "angle": 1.1,
        "quality": 70,
        "noise": 5.5,
        "blur": 0.5,
        "shadow": 0.08,
        "lines": [
            "Kolej Kediaman Tun Dr. Ismail",
            "",
            "Tarikh Laporan : 10 Disember 2026",
            "Masa           : 8.15 malam",
            "Tempat         : Bilik 214, Blok C",
            "Pelapor        : Lim Wei Sheng (A123456)",
            "",
            "Pada tarikh dan masa tersebut, saya mendapati pintu bilik saya",
            "telah dipecahkan dan sebuah komputer riba jenama Dell hilang.",
            "Saya juga mendapati laci meja telah dibuka dan dokumen kursus",
            "bertaburan di atas lantai.",
            "",
            "Kejadian dipercayai berlaku antara pukul 6.30 petang hingga",
            "7.45 malam semasa saya menghadiri kelas di Fakulti Sains.",
            "",
            "Saya telah menghubungi pegawai keselamatan kampus dan membuat",
            "laporan di Balai Polis Serdang pada pukul 10.20 malam.",
            "",
            "Barang yang hilang:",
            "1. Komputer riba Dell XPS 13, nombor siri 7H2K9L3",
            "2. Beg sandang hitam berisi pengecas",
            "3. Wang tunai sebanyak RM 250.00",
            "",
            "Saya berharap pihak berkuasa dapat menyiasat kejadian ini.",
            "",
            "Disediakan oleh,",
            "Lim Wei Sheng",
        ],
    },
    {
        "name": "invois_perkhidmatan",
        "title": "INVOIS",
        "font": "arial",
        "dpi": 200,
        "angle": -0.4,
        "quality": 72,
        "noise": 3.5,
        "blur": 0.35,
        "shadow": 0.0,
        "lines": [
            "MEGA CETAK DIGITAL ENTERPRISE",
            "No. 88, Jalan Industri 5, Kawasan Perindustrian Puchong",
            "47100 Puchong, Selangor",
            "",
            "No. Invois : INV-2026-1187",
            "Tarikh     : 8 Disember 2026",
            "Kepada     : Koperasi Seri Murni Berhad",
            "",
            "Bil  Butiran                        Kuantiti   Harga Seunit   Jumlah",
            "1    Kad nama rasmi                 500        RM 1.20        RM 600.00",
            "2    Fail kulit keras A4            120        RM 8.50        RM 1,020.00",
            "3    Cetakan sepanduk 3x8 kaki      2          RM 145.00      RM 290.00",
            "",
            "Jumlah Kecil                                        RM 1,910.00",
            "Diskaun                                              RM    95.50",
            "Cukai Perkhidmatan 6%                                RM   108.87",
            "Jumlah Keseluruhan                                   RM 1,923.37",
            "",
            "Bayaran hendaklah dibuat dalam tempoh 30 hari dari tarikh invois.",
            "Bank: CIMB Bank Berhad   No. Akaun: 8002345678",
        ],
    },
    {
        "name": "senarai_hadir",
        "title": "SENARAI KEHADIRAN",
        "font": "times",
        "dpi": 150,
        "angle": 0.7,
        "quality": 70,
        "noise": 4.0,
        "blur": 0.4,
        "shadow": 0.0,
        "lines": [
            "KURSUS KESELAMATAN MAKANAN",
            "",
            "Tarikh : 5 Disember 2026",
            "Tempat : Bilik Latihan Aras 3",
            "",
            "Bil  Nama                          No. Kad Pengenalan",
            "1    Siti Nurhaliza binti Hassan   900315-08-6642",
            "2    Ramesh a/l Subramaniam        871120-14-5531",
            "3    Nurul Izzah binti Ahmad       020714-06-4488",
            "4    Tan Chee Keong                940903-10-7726",
            "5    Farah Adibah binti Razak      990126-04-3390",
            "6    Mohd Syafiq bin Osman         880622-01-9175",
            "",
            "Jumlah Hadir : 6 orang",
            "Disediakan oleh : Halimah binti Salleh",
        ],
    },
    {
        "name": "fotokopi_notis_serong",
        "title": "NOTIS PEMOTONGAN AIR",
        "font": "arial",
        "dpi": 110,
        "angle": 2.2,
        "quality": 45,
        "noise": 10.0,
        "blur": 0.9,
        "shadow": 0.14,
        "lines": [
            "SYARIKAT AIR NEGERI SELANGOR",
            "",
            "Kepada: Penghuni No. 17, Jalan Melati 4,",
            "Taman Sri Indah, 43300 Seri Kembangan.",
            "",
            "Tuan/Puan,",
            "",
            "PEMOTONGAN BEKALAN AIR KERANA TUNGGAKAN",
            "",
            "Adalah dimaklumkan bahawa bekalan air ke premis tuan/puan akan",
            "dipotong pada 19 Disember 2026 kerana tunggakan sebanyak",
            "RM 386.40 bagi tiga bulan berturut-turut.",
            "",
            "Bayaran boleh dibuat di kaunter kami atau melalui portal rasmi.",
            "Bekalan akan disambung semula dalam tempoh 24 jam selepas",
            "bayaran penuh diterima.",
            "",
            "Sekian, terima kasih.",
            "",
            "Pengurus Wilayah",
            "Zulkifli bin Ab Rahman",
        ],
    },
    {
        "name": "gambar_telefon_resit",
        "title": "RESIT PEMBELIAN",
        "font": "calibri",
        "dpi": 140,
        "angle": -2.8,
        "quality": 50,
        "noise": 8.0,
        "blur": 0.8,
        "shadow": 0.3,
        "perspective": [0.03, 0.05, -0.02, 0.02, 0.01, -0.03, -0.01, 0.04],
        "lines": [
            "KEDAI ALAT TULIS SINAR JAYA",
            "No. 5, Jalan Pasar Baru, 50000 Kuala Lumpur",
            "",
            "Tarikh : 13 Disember 2026",
            "No. Resit : 004521",
            "",
            "Kertas A4 80 gsm        5 rim    RM  62.50",
            "Pena gel hitam           2 kotak  RM  18.00",
            "Fail plastik A4         10 unit   RM  25.00",
            "",
            "Jumlah                   RM 105.50",
            "Tunai                    RM 110.00",
            "Baki                     RM   4.50",
            "",
            "Terima kasih. Sila simpan resit ini.",
        ],
    },
    {
        "name": "imbas_serong_senarai",
        "title": "SENARAI TUGAS",
        "font": "times",
        "dpi": 120,
        "angle": 1.6,
        "quality": 55,
        "noise": 6.0,
        "blur": 0.6,
        "shadow": 0.1,
        "lines": [
            "UNIT PENTADBIRAN",
            "",
            "Tarikh : 9 Disember 2026",
            "",
            "1. Sediakan surat jemputan untuk mesyuarat bulanan.",
            "2. Kemas kini senarai nombor telefon ahli jawatankuasa.",
            "3. Semak tuntutan perjalanan bagi bulan November.",
            "4. Failkan minit mesyuarat dalam sistem rekod.",
            "5. Hubungi pembekal percetakan sebelum 12 Disember.",
            "",
            "Semua tugas hendaklah selesai sebelum 16 Disember 2026.",
            "",
            "Penyelia: Rohana binti Idris",
        ],
    },
    {
        "name": "arahan_kerja",
        "title": "ARAHAN KERJA",
        "font": "arial",
        "dpi": 150,
        "angle": 0.0,
        "quality": 65,
        "noise": 6.0,
        "blur": 0.5,
        "shadow": 0.16,
        "speckles": 260,
        "lines": [
            "PENYELENGGARAAN PENYAMAN UDARA",
            "",
            "Langkah 1: Tutup suis utama dan pasang tanda amaran.",
            "Langkah 2: Tanggalkan penapis udara dan cuci dengan air bersih.",
            "Langkah 3: Periksa paip saliran dan pastikan tiada sekatan.",
            "Langkah 4: Ukur suhu keluar menggunakan termometer digital.",
            "Langkah 5: Catat bacaan dalam borang penyelenggaraan.",
            "Langkah 6: Pasang semula penutup dan hidupkan suis utama.",
            "",
            "Suhu sasaran: 22 hingga 24 darjah Celsius.",
            "Tekanan gas: 65 psi hingga 70 psi.",
            "",
            "Peringatan: Jangan buka penutup unit luar tanpa sarung tangan.",
            "Hubungi penyelia jika tekanan gas berada di bawah 60 psi.",
            "",
            "Disediakan oleh: Jabatan Penyelenggaraan",
            "Tarikh: 11 Disember 2026",
        ],
    },
]


def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONTS[name], size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int) -> list[str]:
    """Wrap one paragraph to the page width, never splitting a word."""
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _perspective(image: Image.Image, offsets: list[float]) -> Image.Image:
    """Tilt the page as a hand-held phone photo would (offsets in fractions)."""
    width, height = image.size
    source = [(0, 0), (width, 0), (width, height), (0, height)]
    target = [
        (
            source[index][0] + offsets[index * 2] * width,
            source[index][1] + offsets[index * 2 + 1] * height,
        )
        for index in range(4)
    ]
    rows: list[list[float]] = []
    values: list[float] = []
    for (x, y), (u, v) in zip(target, source):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        values.append(u)
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        values.append(v)
    coefficients = np.linalg.solve(np.array(rows), np.array(values))
    return image.transform(
        (width, height),
        Image.Transform.PERSPECTIVE,
        coefficients,
        Image.Resampling.BICUBIC,
        fillcolor=250,
    )


def render(doc: dict, seed: int) -> tuple[Image.Image, str]:
    rng = random.Random(seed)
    dpi = doc["dpi"]
    page = Image.new("L", (int(8.27 * dpi), int(11.69 * dpi)), color=252)
    draw = ImageDraw.Draw(page)
    body_pt = 12 if doc["font"] in ("times", "calibri") else 11
    body = _font(doc["font"], int(body_pt * dpi / 72))
    bold = _font(f"{doc['font']}-bold", int((body_pt + 3) * dpi / 72))
    title_font = _font(f"{doc['font']}-bold", int((body_pt + 6) * dpi / 72))

    margin = int(0.85 * dpi)
    width = page.width - 2 * margin
    y = int(0.8 * dpi)

    # Letterhead rule under the organisation line.
    draw.text((margin, y), doc["title"], font=title_font, fill=20)
    y += int((body_pt + 6) * dpi / 72) + int(0.12 * dpi)
    draw.line((margin, y, margin + width, y), fill=60, width=max(1, dpi // 200))
    y += int(0.22 * dpi)

    line_height = int(body_pt * 1.55 * dpi / 72)
    text_lines: list[str] = [doc["title"]]
    for raw in doc["lines"]:
        if not raw:
            text_lines.append("")
            y += line_height // 2
            continue
        # A line that starts at the margin and fits is kept as written, so the
        # ground truth matches the layout (forms, tables, indented clauses).
        fits = draw.textlength(raw, font=body) <= width
        for line in [raw] if fits else _wrap(draw, raw, body, width):
            if y + line_height > page.height - int(0.7 * dpi):
                raise SystemExit(f"{doc['name']} runs past one page")
            is_heading = line.isupper() and len(line) > 8
            draw.text((margin, y), line, font=bold if is_heading else body, fill=25)
            text_lines.append(line)
            y += line_height
    ground_truth = "\n".join(text_lines) + "\n"

    # --- scan effects -------------------------------------------------------
    if doc["angle"]:
        page = page.rotate(
            doc["angle"], resample=Image.Resampling.BICUBIC, expand=False, fillcolor=250
        )

    if doc.get("perspective"):
        page = _perspective(page, doc["perspective"])

    pixels = np.asarray(page, dtype=np.float32)
    if doc["shadow"]:
        # A soft light fall-off from left to right, like an uneven scanner light.
        gradient = np.linspace(1.0, 1.0 - doc["shadow"], pixels.shape[1], dtype=np.float32)
        pixels *= gradient[None, :]
    noise = np.random.default_rng(seed).normal(0.0, doc["noise"], pixels.shape)
    pixels = np.clip(pixels + noise, 0, 255)

    page = Image.fromarray(pixels.astype(np.uint8), mode="L")
    if doc["blur"]:
        page = page.filter(ImageFilter.GaussianBlur(doc["blur"]))
    if doc.get("speckles"):
        dust = Image.new("L", page.size, 0)
        dd = ImageDraw.Draw(dust)
        for _ in range(int(doc["speckles"])):
            x = rng.randrange(page.width)
            y = rng.randrange(page.height)
            size = rng.choice([1, 1, 2, 2, 3])
            dd.rectangle((x, y, x + size, y + size), fill=rng.randrange(70, 140))
        page = Image.composite(Image.new("L", page.size, 40), page, dust)
    return page, ground_truth


def main() -> None:
    IMAGES.mkdir(parents=True, exist_ok=True)
    TRUTH.mkdir(parents=True, exist_ok=True)
    for index, doc in enumerate(DOCUMENTS):
        page, truth = render(doc, seed=20261214 + index)
        target = IMAGES / f"{doc['name']}.jpg"
        page.save(target, "JPEG", quality=doc["quality"], optimize=True, dpi=(doc["dpi"], doc["dpi"]))
        (TRUTH / f"{doc['name']}.txt").write_text(truth, encoding="utf-8")
        print(f"{target.name:32s} {target.stat().st_size / 1024:7.1f} KB")
    print(f"{len(DOCUMENTS)} documents written to {IMAGES}")


if __name__ == "__main__":
    sys.exit(main())

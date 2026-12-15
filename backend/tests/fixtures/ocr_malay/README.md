# Malay OCR corpus

Eleven Malay documents used to measure what Tesseract does with the `msa` pack
before OCR is enabled in production.

**The text is real Malay office wording. The images are rendered scans, not
photographs of paper.** Each page is drawn with a Windows font, then given scan
effects: small skew, sensor noise, paper tint, uneven light, JPEG compression,
and (for one page) a phone-photo perspective tilt. They stand in for real scans;
they are not a substitute for them.

No customer data, names or numbers from a real person are used. The names, IC
numbers, account numbers and amounts are invented.

## Contents

| File | Kind | Scan condition |
|---|---|---|
| `surat_permohonan_cuti.jpg` | formal leave letter | 200 DPI, 0.4° skew |
| `notis_mesyuarat.jpg` | meeting notice | 200 DPI, −0.6° skew, soft shadow |
| `borang_permohonan.jpg` | equipment loan form | 200 DPI, 0.9° skew |
| `resit_bayaran.jpg` | utility receipt | 200 DPI, 0.2° skew, strong shadow |
| `laporan_kejadian.jpg` | incident report | 200 DPI, 1.1° skew |
| `invois_perkhidmatan.jpg` | invoice with a table | 200 DPI, −0.4° skew |
| `senarai_hadir.jpg` | attendance list with IC numbers | 150 DPI, 0.7° skew |
| `fotokopi_notis_serong.jpg` | water-cut notice, photocopy | 110 DPI, 2.2° skew, quality 45 |
| `gambar_telefon_resit.jpg` | shop receipt photo | 140 DPI, 2.8° skew, perspective, shadow 0.30 |
| `imbas_serong_senarai.jpg` | task list | 120 DPI, 1.6° skew |
| `arahan_kerja.jpg` | work instruction | 150 DPI, dust speckles, shadow |

`truth/<name>.txt` is written by the generator from the same lines it draws, so
the ground truth has no transcription errors of its own.

## Regenerate and measure

Run from `backend/`:

```bash
./.venv/Scripts/python.exe -B tests/fixtures/ocr_malay/generate_corpus.py
./.venv/Scripts/python.exe -B -m tests.ai_intent.malay_ocr_evaluation
```

The generator is deterministic. The evaluator runs the production reader
(`read_upload`) and prints CER, WER, word accuracy and confidence per document
for each language. Case and punctuation are ignored; word order is kept.

## Measured baseline (2026-12-14)

Tesseract 5.4.0, `msa` installed, default settings (`CASE_OCR_MIN_WIDTH=0`),
`CASE_OCR_LANG=eng+msa`:

| Document | Words | CER | WER | Word accuracy | Digits correct | Confidence |
|---|---:|---:|---:|---:|---:|---:|
| arahan_kerja | 98 | 0.000 | 0.000 | 1.000 | 13/13 | 95.20 |
| borang_permohonan | 113 | 0.000 | 0.000 | 1.000 | 13/13 | 92.84 |
| fotokopi_notis_serong | 84 | 0.000 | 0.000 | 1.000 | 8/8 | 93.81 |
| gambar_telefon_resit | 65 | 0.106 | 0.308 | 0.692 | 13/23 | 81.67 |
| imbas_serong_senarai | 56 | 0.000 | 0.000 | 1.000 | 10/10 | 94.88 |
| invois_perkhidmatan | 111 | 0.003 | 0.036 | 0.964 | 40/41 | 92.99 |
| laporan_kejadian | 135 | 0.000 | 0.000 | 1.000 | 19/19 | 93.07 |
| notis_mesyuarat | 102 | 0.000 | 0.000 | 1.000 | 15/15 | 95.36 |
| resit_bayaran | 78 | 0.000 | 0.000 | 1.000 | 20/20 | 86.85 |
| senarai_hadir | 75 | 0.000 | 0.000 | 1.000 | 28/28 | 92.83 |
| surat_permohonan_cuti | 135 | 0.000 | 0.000 | 1.000 | 21/21 | 93.49 |

- Mean word accuracy 0.969 (micro 0.977), mean CER 0.010.
- Digits correct 200/211; the losses are almost all on the tilted phone photo.
- Mean confidence 92.09; every reading was above the `OCR_LOW_CONFIDENCE` value
  of 60, including the page that lost 31% of its words.

Language comparison (mean word accuracy / digits correct):

| Setting | Mean word accuracy | CER | Digits | Mean confidence |
|---|---:|---:|---:|---:|
| `eng+msa` | 0.969 | 0.010 | 200/211 | 92.09 |
| `msa` | 0.964 | 0.011 | 199/211 | 93.38 |
| `eng` | 0.966 | 0.013 | 201/211 | 87.50 |

Setting `CASE_OCR_MIN_WIDTH=1600` made every language worse: `eng+msa` word
accuracy fell to 0.946 and CER rose to 0.045. Upscaling low-resolution scans
with bicubic interpolation magnifies compression artefacts. Do not turn it on
without measuring the real scans first.

## What this set cannot tell you

- It is rendered, not photographed. It has no stamps, signatures, handwriting,
  carbon copies, staples, folds, bank logos or coloured forms. Real Malaysian
  documents often have all of these.
- The text is one author's wording. It is not sampled from real cases.
- Eleven pages is enough to find failure modes, not enough for a general
  accuracy claim.
- The holdout is not independent of the author, and no template owner has
  reviewed it.

Use it as a floor: any real scan that scores worse than this needs attention.

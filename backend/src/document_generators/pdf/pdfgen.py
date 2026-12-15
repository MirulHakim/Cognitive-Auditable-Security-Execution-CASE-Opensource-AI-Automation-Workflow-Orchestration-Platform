"""CASE — AI PDF CLI, drafting one PDF from a terminal request.

The AI call goes through the one shared client in `src/ai_intent/llm.py`, so the
Ollama endpoint, model and API key come from Workspace Settings (or their env
defaults). This file builds no client and holds no host address.

Run it from `backend/`: `python -m src.document_generators.pdf.pdfgen`
"""

import asyncio
import sys
from pathlib import Path

# Add current folder to sys.path so it can locate pdf_builder and schemas
CURRENT_DIR = Path(__file__).parent.resolve()
if str(CURRENT_DIR) not in sys.path:
    sys.path.append(str(CURRENT_DIR))

from src.ai_intent.llm import LlmClient, get_llm_client
from src.document_generators.pdf.pdf_builder import generate_pdf_safely
from src.document_generators.pdf.schemas import PDFDocumentSchema

# =====================================================================
# 1. Generation settings (the client itself is the shared one)
# =====================================================================
TEMPERATURE = 0.1

# =====================================================================
# 2. Define System Prompt for Document Design
# =====================================================================
system_prompt = (
    "You are an expert Executive Document Designer. "
    "Your job is to convert user requests into clear, well-structured PDF document data. "
    "REQUIREMENTS:\n"
    "1. Always choose a clean filename ending in '.pdf'.\n"
    "2. Provide a strong document title and helpful subtitle.\n"
    "3. Structure text into logical sections with descriptive headings and body paragraphs.\n"
    "4. If the prompt contains numbers, metrics, or comparison data, include a formatted table with column headers."
)


async def draft_pdf(user_request: str, llm: LlmClient | None = None) -> PDFDocumentSchema:
    """Ask the shared client for data shaped by `PDFDocumentSchema`."""
    client = llm or get_llm_client()
    return await client.generate_structured(
        user_request, PDFDocumentSchema, system=system_prompt, temperature=TEMPERATURE
    )


# =====================================================================
# 3. Interactive CLI Loop
# =====================================================================
def main():
    llm = get_llm_client()
    print(f"🔄 Using the shared Ollama client ({llm.model_name})...")
    print("\n📄 AI PDF Generator Tool Ready!")
    print("Type what you want in the PDF (e.g. 'Create a Q3 sales report comparing Product A and Product B').")
    print("Type 'exit' or 'quit' to stop.\n")

    while True:
        try:
            user_input = input("User Request > ").strip()
            if not user_input:
                continue
            if user_input.lower() in ["exit", "quit"]:
                print("Goodbye!")
                break

            print("\n🧠 AI generating document layout & content...")

            # 1. Ask AI to draft structured schema from prompt
            pdf_data: PDFDocumentSchema = asyncio.run(draft_pdf(user_input, llm))

            print(f"  ├─ Document Title: {pdf_data.document_title}")
            print(f"  ├─ Target Filename: {pdf_data.filename}")
            print("🎨 Compiling PDF with ReportLab...")

            # 2. Build the physical PDF file safely
            saved_pdf_path = generate_pdf_safely(pdf_data)

            print(f"✅ Success! PDF saved at: {saved_pdf_path}\n")

        except Exception as e:
            print(f"❌ Error: {e}\n")


if __name__ == "__main__":
    main()

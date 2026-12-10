"""CASE — AI Excel (.xlsx) CLI, drafting one workbook from a terminal request.

The AI call goes through the one shared client in `src/ai_intent/llm.py`, so the
Ollama endpoint, model and API key come from Workspace Settings (or their env
defaults). This file builds no client and holds no host address.

Run it from `backend/`: `python -m src.document_generators.xlsx.excelgen`
"""

import asyncio
import sys
from pathlib import Path

# Add current directory to path
CURRENT_DIR = Path(__file__).parent.resolve()
if str(CURRENT_DIR) not in sys.path:
    sys.path.append(str(CURRENT_DIR))

from src.ai_intent.llm import LlmClient, get_llm_client
from src.document_generators.xlsx.excel_builder import generate_excel_safely
from src.document_generators.xlsx.excel_schemas import ExcelDocumentSchema

# =====================================================================
# 1. Generation settings (the client itself is the shared one)
# =====================================================================
TEMPERATURE = 0.1

# =====================================================================
# 2. Define System Prompt for Spreadsheet Generation
# =====================================================================
system_prompt = (
    "You are an expert Data Analyst & Spreadsheet Specialist. "
    "Your job is to convert user requests into clean, organized Excel spreadsheet datasets. "
    "REQUIREMENTS:\n"
    "1. Pick a clear filename ending in '.xlsx'.\n"
    "2. Provide a descriptive main document title.\n"
    "3. Structure tables with clear column headers and accurate row values.\n"
    "4. Use separate sheets if the request covers distinct categories or time periods."
)


async def draft_excel(user_request: str, llm: LlmClient | None = None) -> ExcelDocumentSchema:
    """Ask the shared client for data shaped by `ExcelDocumentSchema`."""
    client = llm or get_llm_client()
    return await client.generate_structured(
        user_request, ExcelDocumentSchema, system=system_prompt, temperature=TEMPERATURE
    )


# =====================================================================
# 3. Interactive CLI Loop
# =====================================================================
def main():
    llm = get_llm_client()
    print(f"🔄 Using the shared Ollama client ({llm.model_name})...")
    print("\n📊 AI Excel (.xlsx) Generator Tool Ready!")
    print("Type what data you want (e.g., 'Generate an inventory tracking sheet with 5 products, stock levels, and prices').")
    print("Type 'exit' or 'quit' to stop.\n")

    while True:
        try:
            user_input = input("User Request > ").strip()
            if not user_input:
                continue
            if user_input.lower() in ["exit", "quit"]:
                print("Goodbye!")
                break

            print("\n🧠 AI generating structured spreadsheet layout...")
            excel_data: ExcelDocumentSchema = asyncio.run(draft_excel(user_input, llm))

            print(f"  ├─ Title: {excel_data.title}")
            print(f"  ├─ Target Filename: {excel_data.filename}")
            print(f"  ├─ Sheets Generated: {[s.sheet_name for s in excel_data.sheets]}")

            print("🎨 Compiling .xlsx with openpyxl...")
            saved_path = generate_excel_safely(excel_data)

            print(f"✅ Success! Excel file saved at: {saved_path}\n")

        except Exception as e:
            print(f"❌ Error: {e}\n")


if __name__ == "__main__":
    main()

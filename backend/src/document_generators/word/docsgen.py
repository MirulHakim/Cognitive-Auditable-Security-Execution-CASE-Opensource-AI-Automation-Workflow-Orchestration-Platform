"""CASE — AI Word (.docx) CLI, drafting one document from a terminal request.

The AI call goes through the one shared client in `src/ai_intent/llm.py`, so the
Ollama endpoint, model and API key come from Workspace Settings (or their env
defaults). This file builds no client and holds no host address.

Run it from `backend/`: `python -m src.document_generators.word.docsgen`
"""

import asyncio
import sys
from pathlib import Path

# Add current directory to path
CURRENT_DIR = Path(__file__).parent.resolve()
if str(CURRENT_DIR) not in sys.path:
    sys.path.append(str(CURRENT_DIR))

from src.ai_intent.llm import LlmClient, get_llm_client
from src.document_generators.word.word_builder import generate_word_safely
from src.document_generators.word.word_schemas import WordDocumentSchema

# =====================================================================
# 1. Generation settings (the client itself is the shared one)
# =====================================================================
TEMPERATURE = 0.1

# =====================================================================
# 2. Define System Prompt for Word Generation
# =====================================================================
system_prompt = (
    "You are an expert Technical Writer and Document Architect. "
    "Your job is to convert user requests into clean, well-structured Word document data (.docx). "
    "REQUIREMENTS:\n"
    "1. Pick a clear filename ending in '.docx'.\n"
    "2. Provide a professional document title and subtitle.\n"
    "3. Divide content into logical sections with clear headings, detailed paragraphs, and helpful bullet points where appropriate."
)


async def draft_word(user_request: str, llm: LlmClient | None = None) -> WordDocumentSchema:
    """Ask the shared client for data shaped by `WordDocumentSchema`."""
    client = llm or get_llm_client()
    return await client.generate_structured(
        user_request, WordDocumentSchema, system=system_prompt, temperature=TEMPERATURE
    )


# =====================================================================
# 3. Interactive CLI Loop
# =====================================================================
def main():
    llm = get_llm_client()
    print(f"🔄 Using the shared Ollama client ({llm.model_name})...")
    print("\n📝 AI Word (.docx) Generator Tool Ready!")
    print("Type what you want written (e.g., 'Write a project charter for an automated security orchestration pipeline').")
    print("Type 'exit' or 'quit' to stop.\n")

    while True:
        try:
            user_input = input("User Request > ").strip()
            if not user_input:
                continue
            if user_input.lower() in ["exit", "quit"]:
                print("Goodbye!")
                break

            print("\n🧠 AI drafting document layout & content...")
            word_data: WordDocumentSchema = asyncio.run(draft_word(user_input, llm))

            print(f"  ├─ Title: {word_data.document_title}")
            print(f"  ├─ Target Filename: {word_data.filename}")
            print(f"  ├─ Sections Created: {len(word_data.sections)}")

            print("🎨 Compiling .docx with python-docx...")
            saved_path = generate_word_safely(word_data)

            print(f"✅ Success! Word document saved at: {saved_path}\n")

        except Exception as e:
            print(f"❌ Error: {e}\n")


if __name__ == "__main__":
    main()

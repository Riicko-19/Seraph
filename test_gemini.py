#!/usr/bin/env python3
"""
Test Gemini API Integration
"""

import os
from dotenv import load_dotenv

load_dotenv()

print("="*80)
print("TESTING GEMINI API")
print("="*80 + "\n")

api_key = os.getenv('GOOGLE_API_KEY')
print("API key loaded from .env" if api_key else "GOOGLE_API_KEY is not set")

try:
    # The pipeline's own provider, so this tests the model and SDK it will use.
    from seraphs.llm import GeminiProvider

    result = GeminiProvider().complete(
        "You extract obligations. Reply with JSON.",
        "Extract one obligation from: 'All banks must implement enhanced KYC by Dec 31, 2024.' "
        "Fields: text, deadline, type.",
        2048, 0.1,
    )
    print(f"\nModel: {result.model}\nResponse:\n{result.text}")
    print(f"Tokens: {result.tokens_in} in, {result.tokens_out} out, ${result.cost_usd:.5f}")
except Exception as e:
    print(f"\nError: {type(e).__name__}: {e}")

print("\n" + "="*80)
print("Test Complete")
print("="*80)

Overview

SpendSense AI is a backend system for tracking and analyzing personal expenses. It allows users to securely add, categorize, and review their spending, providing a foundation for AI-driven insights in the future.

Who is it for?

Developers looking for a modular FastAPI backend example

Users who want to track expenses programmatically

AI/Finance enthusiasts exploring intelligent analytics

Features

Expense Management: Add, update, delete, and retrieve expenses

Authentication & Security: Multi-user authentication with JWT tokens and password hashing

Database Persistence: SQLite backend (PostgreSQL compatible)

API Documentation: Swagger UI for testing and exploring endpoints

Extensible Design: Modular structure for AI integrations or reporting tools

Limitations

CSV import (Import page) has these known gaps:

Separate debit/credit columns: exports that put money out and money in in two different columns aren't supported; the file needs a single amount column. Combine the columns in a spreadsheet first.

Decimal commas: amounts written with a comma as the decimal separator (e.g. 12,50) are rejected as unreadable. Only a dot is accepted as the decimal point; commas are read as thousands separators (1,234.56).

Masking of 9+ digit numbers: to keep card and account numbers out of SpendSense, any run of 9 or more digits in a description (and any 13-19 digit card-like number) is masked to its last 4 digits, e.g. ****6789. Long reference or order numbers get masked too.

Chatbot evaluation

backend/evaluation/ measures the AI assistant's accuracy on 100 labeled questions (75 everyday spending questions, 15 messy ones with typos and slang, 10 out-of-scope or prompt-injection attempts) against a seeded dataset whose correct answers are computed with SQL. The set is split 50/50 into design and held-out halves before anything runs; the held-out half is the reported result. Run it from backend/ with: python -m evaluation.chatbot.run (add --live to call Claude Haiku for uncached questions; responses are cached so reruns are free). Results, the most informative failures and the limitations are in backend/evaluation/chatbot.md.

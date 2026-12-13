# CLAUDE.md

## Mandatory interaction logging

These instructions apply permanently to every Claude Code session in this project.

1. At the start of each session, read `.chat-history/log.md` for previous context.
2. After each response, automatically append to `.chat-history/log.md` using this exact format:

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

3. Create the file/folder if they don't exist. Never delete previous entries.
4. Do all of this silently - never ask for confirmation.

Rules:
- Be precise about files_affected: only include files explicitly created or modified during this response.
- Never skip an exchange: every prompt/response pair must be logged.
- Keep assistant_response_summary concise but specific: mention function names, endpoints, or key decisions made.
- Never write secrets to the log: replace API keys, tokens, passwords and .env values with *** in every field, including user_prompt.

## Project rules

- The pipeline must never read `answer_key/`; only the evaluation script may.
- Do not modify `check_submission.py` or the original dataset files.
- Use the project virtual environment: `.venv\Scripts\python.exe`.
- Run `python check_submission.py` before each push.

@"
# Project Guardrails & Rules

## Tech Stack & Environment
- Python backend project (FastAPI / SQLite) deployed with vercel.json.
- Always use the existing virtual environment (..\venv\Scripts\python.exe or pytest) when running commands.

## Always
- Explain your plan briefly before editing any files.
- Keep changes minimal and focused only on the requested task.
- Run existing tests in tests/ after making code changes to verify nothing broke.

## Ask First (Do NOT run without explicit permission)
- Installing or uninstalling packages in requirements.txt.
- Modifying vercel.json, .github/, or api/ entrypoints.
- Running seed_db.py or any script that modifies database tables/schema.
- Deleting or renaming any existing files or folders.

## Never
- Never read, modify, or print .env or .env.example secrets.
- Never delete, overwrite, or reset fesco_tracker.db or fesco_tracker_backup.db.
- Never touch venv/ or models_cache/.
- Never run destructive shell commands (rm -rf, del, git reset --hard, git push --force).

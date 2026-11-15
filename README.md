# Gymbro Backend

A small Django REST Framework backend for local development, using SQLite.

Requires Python 3.13. Local settings work without a `.env` file.

## Setup

Run these commands in PowerShell from this folder:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements/local.txt
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py init_seed
.\.venv\Scripts\python.exe manage.py runserver
```

- [API documentation](http://127.0.0.1:8000/api/docs/)
- [Django admin](http://127.0.0.1:8000/admin/)

## Sample data

`init_seed` creates the fictional city `city-a`, 6 chains, 44 gyms (40 active)
and these verified accounts:

| Email | Role |
| --- | --- |
| user@example.com | User |
| user2@example.com | User |
| staff@example.com | Staff, without superuser privileges |
| admin@example.com | Superuser |

New accounts use the password `TestPassword123!`. Running the seed again
preserves existing accounts and catalogue records.

The command only runs with local settings. Use `--dry-run` to preview changes
or `--update-existing` to update existing catalogue records.

Anonymous CSV files are in `apps/gyms/data/city-a/`.

## Checks

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
```

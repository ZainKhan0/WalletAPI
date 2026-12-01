# Wallet API

A small FastAPI wallet service. Balances and transfer amounts are whole numbers in paise. SQLite stores account balances across restarts.

## Requirements

- Python 3.10 or newer

## Set up and run

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn main:app --reload
```

The API listens at `http://127.0.0.1:8000` and creates `wallet.sqlite` in the current directory. Set `DATABASE_PATH` to use a different SQLite file. Interactive API documentation is available at `/docs`.

## Endpoints

- `POST /accounts` — create an empty account; returns `account_id` and `balance_paise`.
- `POST /deposits` — JSON `{ "account_id": "...", "amount_paise": 1250 }`.
- `POST /transfers` — JSON `{ "from_account_id": "...", "to_account_id": "...", "amount_paise": 500 }`.
- `GET /accounts/{account_id}/balance` — read an account balance.
- `GET /health` — health check.

Amounts must be positive whole paise. Transfers use a SQLite write transaction, so they cannot overdraw an account and the debit and credit happen together. An optional `Idempotency-Key` header makes retries return the original result without applying a transfer again.

## Run tests

```powershell
pytest
```

The tests cover successful and refused transfers, idempotent retries, simultaneous transfers, and persistence after an app restart.

"""A small SQLite-backed wallet API."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Iterator
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

MAX_BALANCE_PAISE = 2**63 - 1


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DepositRequest(StrictModel):
    account_id: str = Field(min_length=1)
    amount_paise: int = Field(gt=0, le=MAX_BALANCE_PAISE, strict=True)


class TransferRequest(StrictModel):
    from_account_id: str = Field(min_length=1)
    to_account_id: str = Field(min_length=1)
    amount_paise: int = Field(gt=0, le=MAX_BALANCE_PAISE, strict=True)


@contextmanager
def _connect(database_path: str | Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(database_path, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _initialize_database(database_path: str | Path) -> None:
    path = Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(path) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY,
                balance_paise INTEGER NOT NULL DEFAULT 0 CHECK (balance_paise >= 0),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );

            CREATE TABLE IF NOT EXISTS idempotency_keys (
                key TEXT PRIMARY KEY,
                request_hash TEXT NOT NULL,
                response_status INTEGER NOT NULL,
                response_body TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            """
        )


def create_app(database_path: str | Path | None = None) -> FastAPI:
    """Create an app, optionally using a specific SQLite database file."""
    db_path = Path(database_path or os.getenv("DATABASE_PATH", "wallet.sqlite"))
    _initialize_database(db_path)
    app = FastAPI(title="Wallet API", version="1.0.0")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/accounts", status_code=201)
    def create_account() -> dict[str, int | str]:
        account_id = str(uuid4())
        with _connect(db_path) as connection:
            connection.execute("INSERT INTO accounts (id) VALUES (?)", (account_id,))
        return {"account_id": account_id, "balance_paise": 0}

    @app.post("/deposits")
    def deposit(request: DepositRequest) -> dict[str, int | str]:
        with _connect(db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = connection.execute(
                "SELECT balance_paise FROM accounts WHERE id = ?", (request.account_id,)
            ).fetchone()
            if account is None:
                raise HTTPException(status_code=404, detail="Account was not found.")
            if account["balance_paise"] > MAX_BALANCE_PAISE - request.amount_paise:
                raise HTTPException(
                    status_code=409,
                    detail="Deposit would exceed the maximum supported balance.",
                )
            connection.execute(
                "UPDATE accounts SET balance_paise = balance_paise + ? WHERE id = ?",
                (request.amount_paise, request.account_id),
            )
            balance = connection.execute(
                "SELECT balance_paise FROM accounts WHERE id = ?", (request.account_id,)
            ).fetchone()["balance_paise"]
        return {"account_id": request.account_id, "balance_paise": balance}

    @app.post("/transfers")
    def transfer(
        request: TransferRequest,
        response: Response,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, int | str]:
        if request.from_account_id == request.to_account_id:
            raise HTTPException(
                status_code=400,
                detail="Source and destination accounts must be different.",
            )
        if idempotency_key is not None and not 1 <= len(idempotency_key) <= 200:
            raise HTTPException(
                status_code=400,
                detail="Idempotency-Key must contain 1 to 200 characters.",
            )

        canonical_request = json.dumps(
            {
                "from_account_id": request.from_account_id,
                "to_account_id": request.to_account_id,
                "amount_paise": request.amount_paise,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        request_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()

        with _connect(db_path) as connection:
            # A write lock serializes balance checks and both account updates.
            connection.execute("BEGIN IMMEDIATE")
            if idempotency_key:
                previous = connection.execute(
                    "SELECT request_hash, response_status, response_body "
                    "FROM idempotency_keys WHERE key = ?",
                    (idempotency_key,),
                ).fetchone()
                if previous:
                    if previous["request_hash"] != request_hash:
                        raise HTTPException(
                            status_code=409,
                            detail="This idempotency key was already used for a different request.",
                        )
                    response.status_code = previous["response_status"]
                    return json.loads(previous["response_body"])

            source = connection.execute(
                "SELECT balance_paise FROM accounts WHERE id = ?",
                (request.from_account_id,),
            ).fetchone()
            destination = connection.execute(
                "SELECT balance_paise FROM accounts WHERE id = ?",
                (request.to_account_id,),
            ).fetchone()

            if source is None or destination is None:
                status_code = 404
                body: dict[str, int | str] = {
                    "error": "Source or destination account was not found."
                }
            elif destination["balance_paise"] > MAX_BALANCE_PAISE - request.amount_paise:
                status_code = 409
                body = {"error": "Transfer would exceed the maximum supported balance."}
            elif source["balance_paise"] < request.amount_paise:
                status_code = 409
                body = {"error": "Insufficient funds."}
            else:
                connection.execute(
                    "UPDATE accounts SET balance_paise = balance_paise - ? WHERE id = ?",
                    (request.amount_paise, request.from_account_id),
                )
                connection.execute(
                    "UPDATE accounts SET balance_paise = balance_paise + ? WHERE id = ?",
                    (request.amount_paise, request.to_account_id),
                )
                status_code = 201
                body = {
                    "transfer_id": str(uuid4()),
                    "from_account_id": request.from_account_id,
                    "to_account_id": request.to_account_id,
                    "amount_paise": request.amount_paise,
                    "status": "completed",
                }

            if idempotency_key:
                connection.execute(
                    "INSERT INTO idempotency_keys "
                    "(key, request_hash, response_status, response_body) VALUES (?, ?, ?, ?)",
                    (idempotency_key, request_hash, status_code, json.dumps(body)),
                )

        response.status_code = status_code
        return body

    @app.get("/accounts/{account_id}/balance")
    def read_balance(account_id: str) -> dict[str, int | str]:
        with _connect(db_path) as connection:
            account = connection.execute(
                "SELECT balance_paise FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        if account is None:
            raise HTTPException(status_code=404, detail="Account was not found.")
        return {"account_id": account_id, "balance_paise": account["balance_paise"]}

    return app


app = create_app()

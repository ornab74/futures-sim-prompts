#!/usr/bin/env python3
"""
FutureWeave Ω — Repaired Unified Edition
=========================================

This build folds the recent repairs into one file:

FIXED
-----
• HistoryVault no longer overrides Textual Screen.refresh().
• History refresh method is named refresh_history_data().
• FutureWeaveApp never overrides Textual App.log.
• Select.NULL / Select.BLANK are rejected before database access.
• Async history-selection races are cancelled / ignored.
• OPENAI_API_KEY can be entered securely in the TUI.
• FUTUREWEAVE_KEY can be entered securely in the TUI.
• Settings screen for replacing the in-memory OpenAI key.
• Settings screen for rotating the FutureWeave database password.
• Password rotation makes a database backup first.
• Password rotation is transactional.
• Password rotation uses a fresh Scrypt salt.
• Existing encrypted runs and artifacts are re-encrypted.
• Existing database data is preserved.
• Legacy runs.loop_count migration.
• Legacy artifacts.content/content_hash/generation migration.
• Legacy memories(kind,key,value) migration.
• History browser.
• Restore historical user prompt.
• Ctrl+V / Ctrl+Shift+V / Shift+Insert support.
• Adaptive API timeout.
• Retry/backoff with jitter.
• Candidate tournament.
• Recursive prompt generation.
• Counterfactual / observer / adversarial passes.
• SQLite WAL.
• psutil telemetry.

INSTALL
-------

python -m pip install -U \
    openai \
    textual \
    aiosqlite \
    cryptography \
    psutil \
    pyperclip

RUN
---

python -m py_compile main.py
python main.py

OPTIONAL ENVIRONMENT
--------------------

export OPENAI_API_KEY="..."
export FUTUREWEAVE_KEY="..."
export FUTUREWEAVE_MODEL="gpt-5.6"
export FUTUREWEAVE_DATABASE="$HOME/.futureweave_omega.sqlite3"

If OPENAI_API_KEY or FUTUREWEAVE_KEY is missing, the program asks for it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import math
import os
import random
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
import traceback
import unicodedata
import uuid

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import (
    Any,
    Deque,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

import aiosqlite
import psutil

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from openai import AsyncOpenAI

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import (
    Horizontal,
    Vertical,
    VerticalScroll,
)
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    Log,
    Markdown,
    ProgressBar,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
    TextArea,
)

try:
    import pyperclip
except Exception:
    pyperclip = None


# =============================================================================
# CONSTANTS
# =============================================================================

APP_NAME = "FutureWeave Ω"

APP_VERSION = "16.0-unified-repair"

SCHEMA_VERSION = 16


DEFAULT_MODEL = os.getenv(
    "FUTUREWEAVE_MODEL",
    "gpt-5.6",
)


DATABASE_PATH = Path(
    os.getenv(
        "FUTUREWEAVE_DATABASE",
        str(
            Path.home()
            / ".futureweave_omega.sqlite3"
        ),
    )
)


DEFAULT_OUTPUT_TOKENS = int(
    os.getenv(
        "FUTUREWEAVE_MAX_OUTPUT_TOKENS",
        "8000",
    )
)


DEFAULT_CONTINUATION_TOKENS = 5000

DEFAULT_RETRY_ATTEMPTS = 5

MAX_OBJECTIVE_CHARS = 100_000

MAX_CLIPBOARD_CHARS = 2_000_000

MIN_LOOPS = 1

MAX_LOOPS = 20


ENCRYPTION_FORMAT = (
    "futureweave-aesgcm"
)

ENCRYPTION_VERSION = 5


# =============================================================================
# GENERAL UTILITIES
# =============================================================================

def utc_iso() -> str:
    return (
        datetime.now(
            timezone.utc
        )
        .isoformat(
            timespec="milliseconds"
        )
        .replace(
            "+00:00",
            "Z",
        )
    )


def backup_timestamp() -> str:
    return datetime.now().strftime(
        "%Y%m%d-%H%M%S"
    )


def random_id(
    prefix: str,
) -> str:
    return (
        f"{prefix}_"
        f"{uuid.uuid4().hex}"
    )


def clamp(
    value: float,
    minimum: float,
    maximum: float,
) -> float:
    return max(
        minimum,
        min(
            maximum,
            value,
        ),
    )


def safe_int(
    value: Any,
    default: int = 0,
) -> int:
    try:
        return int(
            value
        )

    except Exception:
        return default


def safe_float(
    value: Any,
    default: float = 0.0,
) -> float:
    try:
        result = float(
            value
        )

        if (
            math.isnan(result)
            or math.isinf(result)
        ):
            return default

        return result

    except Exception:
        return default


def normalize_text(
    value: str,
) -> str:
    return (
        unicodedata
        .normalize(
            "NFKC",
            value,
        )
        .replace(
            "\r\n",
            "\n",
        )
        .replace(
            "\r",
            "\n",
        )
        .replace(
            "\x00",
            "",
        )
    )


def sha256_text(
    value: str,
) -> str:
    return hashlib.sha256(
        value.encode(
            "utf-8"
        )
    ).hexdigest()


def stable_json(
    value: Any,
) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(
            ",",
            ":",
        ),
        default=str,
    )


def pretty_json(
    value: Any,
) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        default=str,
    )


def truncate_middle(
    value: str,
    maximum: int,
) -> str:
    if len(value) <= maximum:
        return value

    half = max(
        1,
        maximum // 2,
    )

    return (
        value[:half]
        + "\n\n"
        + "...<CONTEXT COMPACTED>..."
        + "\n\n"
        + value[-half:]
    )


def looks_like_api_key(
    value: str,
) -> bool:
    value = value.strip()

    return bool(
        len(value) >= 20
        and " " not in value
        and "\n" not in value
    )


# =============================================================================
# TEXTUAL SELECT COMPATIBILITY
# =============================================================================

def is_select_sentinel(
    value: Any,
) -> bool:
    """
    Handles Textual versions exposing either:

        Select.NULL
        Select.BLANK

    and prevents accidental conversion to strings such as:

        "Select.NULL"

    which previously reached SQLite.
    """

    if value is None:
        return True

    null_value = getattr(
        Select,
        "NULL",
        None,
    )

    blank_value = getattr(
        Select,
        "BLANK",
        None,
    )

    if (
        null_value is not None
        and value is null_value
    ):
        return True

    if (
        blank_value is not None
        and value is blank_value
    ):
        return True

    text = str(
        value
    ).strip()

    return text in {
        "",
        "None",
        "NULL",
        "BLANK",
        "Select.NULL",
        "Select.BLANK",
    }


# =============================================================================
# ENUMS
# =============================================================================

class Stage(
    str,
    Enum,
):
    ARCHITECT = "architect"

    META = "meta"

    HYPER = "hyper"

    SIMULATION = "simulation"

    OBSERVER = "observer"

    COUNTERFACTUAL = (
        "counterfactual"
    )

    ADVERSARIAL = (
        "adversarial"
    )

    SYNTHESIS = "synthesis"


class SimulationMode(
    str,
    Enum,
):
    GENERAL = "general"

    STRATEGY = "strategy"

    ENGINEERING = (
        "engineering"
    )

    RESEARCH = "research"

    PRODUCT = "product"

    TECHNOLOGY = (
        "technology"
    )

    SCIENCE = "science"

    OPERATIONS = (
        "operations"
    )

    CREATIVE = "creative"

    CYBERSECURITY = (
        "cybersecurity"
    )


# =============================================================================
# CONFIGURATION
# =============================================================================

@dataclass(
    slots=True
)
class ModelConfig:
    model: str = DEFAULT_MODEL

    max_output_tokens: int = (
        DEFAULT_OUTPUT_TOKENS
    )

    continuation_tokens: int = (
        DEFAULT_CONTINUATION_TOKENS
    )

    retry_attempts: int = (
        DEFAULT_RETRY_ATTEMPTS
    )

    timeout_floor: float = 30.0

    timeout_ceiling: float = 300.0

    concurrency: int = 3

    candidates: int = 2


@dataclass(
    slots=True
)
class EngineConfig:
    loops: int = 3

    prompt_depth: int = 2

    mode: SimulationMode = (
        SimulationMode.GENERAL
    )

    encryption: bool = True

    counterfactuals: bool = True

    adversarial: bool = True

    model: ModelConfig = field(
        default_factory=(
            ModelConfig
        )
    )


# =============================================================================
# CRYPTO
# =============================================================================

def looks_encrypted(
    value: Any,
) -> bool:
    if not isinstance(
        value,
        str,
    ):
        return False

    try:
        obj = json.loads(
            value
        )

    except Exception:
        return False

    if not isinstance(
        obj,
        dict,
    ):
        return False

    return bool(
        (
            "nonce" in obj
            and "ciphertext" in obj
        )
        or (
            "n" in obj
            and "c" in obj
        )
    )


class CryptoBox:
    """
    AES-256-GCM.

    Password -> Scrypt -> 256-bit key.

    The salt is stored in metadata.
    The password is NOT stored in SQLite.
    """

    def __init__(
        self,
        passphrase: str,
        salt: bytes,
    ):
        if not passphrase:
            raise ValueError(
                (
                    "FutureWeave encryption "
                    "password is empty."
                )
            )

        kdf = Scrypt(
            salt=salt,
            length=32,
            n=2**15,
            r=8,
            p=1,
        )

        key = kdf.derive(
            passphrase.encode(
                "utf-8"
            )
        )

        self._aes = AESGCM(
            key
        )

    def encrypt(
        self,
        plaintext: str,
        aad: str,
    ) -> str:
        nonce = secrets.token_bytes(
            12
        )

        ciphertext = (
            self._aes.encrypt(
                nonce,
                plaintext.encode(
                    "utf-8"
                ),
                aad.encode(
                    "utf-8"
                ),
            )
        )

        return stable_json(
            {
                "format":
                    ENCRYPTION_FORMAT,

                "version":
                    ENCRYPTION_VERSION,

                "nonce":
                    base64
                    .urlsafe_b64encode(
                        nonce
                    )
                    .decode(
                        "ascii"
                    ),

                "ciphertext":
                    base64
                    .urlsafe_b64encode(
                        ciphertext
                    )
                    .decode(
                        "ascii"
                    ),
            }
        )

    def decrypt(
        self,
        envelope: str,
        aad: str,
    ) -> str:
        if not looks_encrypted(
            envelope
        ):
            return envelope

        obj = json.loads(
            envelope
        )

        nonce_text = (
            obj.get(
                "nonce"
            )
            or obj.get(
                "n"
            )
        )

        ciphertext_text = (
            obj.get(
                "ciphertext"
            )
            or obj.get(
                "c"
            )
        )

        if not nonce_text:
            raise ValueError(
                (
                    "Encrypted envelope "
                    "has no nonce."
                )
            )

        if not ciphertext_text:
            raise ValueError(
                (
                    "Encrypted envelope "
                    "has no ciphertext."
                )
            )

        nonce = (
            base64
            .urlsafe_b64decode(
                nonce_text
            )
        )

        ciphertext = (
            base64
            .urlsafe_b64decode(
                ciphertext_text
            )
        )

        plaintext = (
            self._aes.decrypt(
                nonce,
                ciphertext,
                aad.encode(
                    "utf-8"
                ),
            )
        )

        return plaintext.decode(
            "utf-8"
        )


# =============================================================================
# DATABASE
# =============================================================================

class Database:
    def __init__(
        self,
        path: Path,
    ):
        self.path = path

        self.connection: Optional[
            aiosqlite.Connection
        ] = None

        self.crypto: Optional[
            CryptoBox
        ] = None

        self.backup_path: Optional[
            Path
        ] = None

    # =========================================================================
    # CONNECTION
    # =========================================================================

    def db(
        self,
    ) -> aiosqlite.Connection:
        if self.connection is None:
            raise RuntimeError(
                "Database is not open."
            )

        return self.connection

    async def open(
        self,
    ) -> None:
        if self.connection is not None:
            return

        self.path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        await self.create_backup(
            "startup"
        )

        self.connection = (
            await aiosqlite.connect(
                self.path
            )
        )

        self.connection.row_factory = (
            aiosqlite.Row
        )

        for pragma in (
            "PRAGMA foreign_keys=ON",
            "PRAGMA journal_mode=WAL",
            "PRAGMA synchronous=NORMAL",
            "PRAGMA temp_store=MEMORY",
            "PRAGMA busy_timeout=15000",
        ):
            await self.connection.execute(
                pragma
            )

        await self.migrate()

    async def close(
        self,
    ) -> None:
        if self.connection:
            await self.connection.close()

        self.connection = None

        self.crypto = None

    # =========================================================================
    # BACKUPS
    # =========================================================================

    async def create_backup(
        self,
        reason: str,
    ) -> Optional[Path]:
        if not self.path.exists():
            return None

        if (
            self.path.stat().st_size
            <= 0
        ):
            return None

        safe_reason = re.sub(
            r"[^A-Za-z0-9_.-]+",
            "-",
            reason,
        ).strip(
            "-"
        )

        backup = (
            self.path.with_name(
                (
                    self.path.name
                    + "."
                    + safe_reason
                    + "-"
                    + backup_timestamp()
                )
            )
        )

        def perform() -> None:
            source = sqlite3.connect(
                str(
                    self.path
                )
            )

            destination = (
                sqlite3.connect(
                    str(
                        backup
                    )
                )
            )

            try:
                source.backup(
                    destination
                )

                destination.commit()

            finally:
                destination.close()

                source.close()

        await asyncio.to_thread(
            perform
        )

        self.backup_path = backup

        return backup

    # =========================================================================
    # INTROSPECTION
    # =========================================================================

    async def table_exists(
        self,
        table: str,
    ) -> bool:
        async with self.db().execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE
                type='table'
                AND name=?
            LIMIT 1
            """,
            (
                table,
            ),
        ) as cursor:
            row = (
                await cursor.fetchone()
            )

        return row is not None

    async def describe_table(
        self,
        table: str,
    ) -> List[
        Dict[str, Any]
    ]:
        async with self.db().execute(
            f'PRAGMA table_info("{table}")'
        ) as cursor:
            rows = (
                await cursor.fetchall()
            )

        return [
            {
                "cid":
                    int(
                        row[0]
                    ),

                "name":
                    str(
                        row[1]
                    ),

                "type":
                    str(
                        row[2]
                        or ""
                    ),

                "notnull":
                    bool(
                        row[3]
                    ),

                "default":
                    row[4],

                "pk":
                    bool(
                        row[5]
                    ),
            }
            for row
            in rows
        ]

    async def table_columns(
        self,
        table: str,
    ) -> Dict[
        str,
        Dict[str, Any],
    ]:
        return {
            column[
                "name"
            ]:
                column
            for column
            in await self.describe_table(
                table
            )
        }

    async def add_column_if_missing(
        self,
        table: str,
        column: str,
        definition: str,
    ) -> None:
        columns = (
            await self.table_columns(
                table
            )
        )

        if column in columns:
            return

        await self.db().execute(
            f'''
            ALTER TABLE "{table}"
            ADD COLUMN "{column}" {definition}
            '''
        )

    # =========================================================================
    # MIGRATION
    # =========================================================================

    async def migrate(
        self,
    ) -> None:
        """
        Additive migration only.

        Existing tables and data are preserved.
        """

        db = self.db()

        try:
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'created',
                    model TEXT NOT NULL DEFAULT '',
                    loops INTEGER NOT NULL DEFAULT 1,
                    objective TEXT NOT NULL DEFAULT '',
                    encrypted INTEGER NOT NULL DEFAULT 0,
                    final_output TEXT,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL DEFAULT '',
                    loop_index INTEGER NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT '',
                    artifact_type TEXT NOT NULL DEFAULT '',
                    parent_id TEXT,
                    payload TEXT NOT NULL DEFAULT '',
                    payload_hash TEXT NOT NULL DEFAULT '',
                    encrypted INTEGER NOT NULL DEFAULT 0,
                    score REAL NOT NULL DEFAULT 0,
                    latency REAL NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS memories (
                    memory_id TEXT PRIMARY KEY,
                    category TEXT NOT NULL DEFAULT 'general',
                    memory_key TEXT NOT NULL DEFAULT '',
                    memory_value TEXT NOT NULL DEFAULT '',
                    weight REAL NOT NULL DEFAULT 0.5,
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS recursive_states (
                    state_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL DEFAULT '',
                    loop_index INTEGER NOT NULL DEFAULT 0,
                    state_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT ''
                );
                """
            )

            # -----------------------------------------------------------------
            # RUNS
            # -----------------------------------------------------------------

            for (
                name,
                definition,
            ) in (
                (
                    "created_at",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "updated_at",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "status",
                    (
                        "TEXT NOT NULL "
                        "DEFAULT 'created'"
                    ),
                ),
                (
                    "model",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "loops",
                    "INTEGER NOT NULL DEFAULT 1",
                ),
                (
                    "objective",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "encrypted",
                    "INTEGER NOT NULL DEFAULT 0",
                ),
                (
                    "final_output",
                    "TEXT",
                ),
                (
                    "error",
                    "TEXT",
                ),
            ):
                await self.add_column_if_missing(
                    "runs",
                    name,
                    definition,
                )

            run_columns = (
                await self.table_columns(
                    "runs"
                )
            )

            if (
                "loop_count"
                in run_columns
                and "loops"
                in run_columns
            ):
                await db.execute(
                    """
                    UPDATE runs
                    SET loops=loop_count
                    WHERE
                        loop_count IS NOT NULL
                        AND loop_count > 0
                        AND (
                            loops IS NULL
                            OR loops < 1
                            OR loops = 1
                        )
                    """
                )

                await db.execute(
                    """
                    UPDATE runs
                    SET loop_count=loops
                    WHERE
                        (
                            loop_count IS NULL
                            OR loop_count < 1
                        )
                        AND loops IS NOT NULL
                        AND loops > 0
                    """
                )

            # -----------------------------------------------------------------
            # ARTIFACTS
            # -----------------------------------------------------------------

            for (
                name,
                definition,
            ) in (
                (
                    "run_id",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "loop_index",
                    "INTEGER NOT NULL DEFAULT 0",
                ),
                (
                    "stage",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "artifact_type",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "parent_id",
                    "TEXT",
                ),
                (
                    "payload",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "payload_hash",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "encrypted",
                    "INTEGER NOT NULL DEFAULT 0",
                ),
                (
                    "score",
                    "REAL NOT NULL DEFAULT 0",
                ),
                (
                    "latency",
                    "REAL NOT NULL DEFAULT 0",
                ),
                (
                    "created_at",
                    "TEXT NOT NULL DEFAULT ''",
                ),
            ):
                await self.add_column_if_missing(
                    "artifacts",
                    name,
                    definition,
                )

            artifact_columns = (
                await self.table_columns(
                    "artifacts"
                )
            )

            if (
                "content"
                in artifact_columns
                and "payload"
                in artifact_columns
            ):
                await db.execute(
                    """
                    UPDATE artifacts
                    SET payload=content
                    WHERE
                        content IS NOT NULL
                        AND content != ''
                        AND (
                            payload IS NULL
                            OR payload=''
                        )
                    """
                )

            if (
                "content_hash"
                in artifact_columns
                and "payload_hash"
                in artifact_columns
            ):
                await db.execute(
                    """
                    UPDATE artifacts
                    SET payload_hash=content_hash
                    WHERE
                        content_hash IS NOT NULL
                        AND content_hash != ''
                        AND (
                            payload_hash IS NULL
                            OR payload_hash=''
                        )
                    """
                )

            if (
                "generation"
                in artifact_columns
                and "loop_index"
                in artifact_columns
            ):
                await db.execute(
                    """
                    UPDATE artifacts
                    SET loop_index=generation
                    WHERE
                        generation IS NOT NULL
                        AND generation >= 0
                        AND (
                            loop_index IS NULL
                            OR loop_index=0
                        )
                    """
                )

            # -----------------------------------------------------------------
            # MEMORIES
            # -----------------------------------------------------------------

            for (
                name,
                definition,
            ) in (
                (
                    "category",
                    (
                        "TEXT NOT NULL "
                        "DEFAULT 'general'"
                    ),
                ),
                (
                    "memory_key",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "memory_value",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "weight",
                    "REAL NOT NULL DEFAULT 0.5",
                ),
                (
                    "created_at",
                    "TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "updated_at",
                    "TEXT NOT NULL DEFAULT ''",
                ),
            ):
                await self.add_column_if_missing(
                    "memories",
                    name,
                    definition,
                )

            memory_columns = (
                await self.table_columns(
                    "memories"
                )
            )

            if (
                "kind"
                in memory_columns
                and "category"
                in memory_columns
            ):
                await db.execute(
                    """
                    UPDATE memories
                    SET category=kind
                    WHERE
                        kind IS NOT NULL
                        AND kind != ''
                        AND (
                            category IS NULL
                            OR category=''
                            OR category='general'
                        )
                    """
                )

            if (
                "key"
                in memory_columns
                and "memory_key"
                in memory_columns
            ):
                await db.execute(
                    """
                    UPDATE memories
                    SET memory_key="key"
                    WHERE
                        "key" IS NOT NULL
                        AND "key" != ''
                        AND (
                            memory_key IS NULL
                            OR memory_key=''
                        )
                    """
                )

            if (
                "value"
                in memory_columns
                and "memory_value"
                in memory_columns
            ):
                await db.execute(
                    """
                    UPDATE memories
                    SET memory_value=value
                    WHERE
                        value IS NOT NULL
                        AND value != ''
                        AND (
                            memory_value IS NULL
                            OR memory_value=''
                        )
                    """
                )

            # -----------------------------------------------------------------
            # NORMALIZATION
            # -----------------------------------------------------------------

            now = utc_iso()

            await db.execute(
                """
                UPDATE runs
                SET loops=1
                WHERE
                    loops IS NULL
                    OR loops < 1
                """
            )

            await db.execute(
                """
                UPDATE runs
                SET status='created'
                WHERE
                    status IS NULL
                    OR status=''
                """
            )

            await db.execute(
                """
                UPDATE runs
                SET created_at=?
                WHERE
                    created_at IS NULL
                    OR created_at=''
                """,
                (
                    now,
                ),
            )

            await db.execute(
                """
                UPDATE runs
                SET updated_at=created_at
                WHERE
                    updated_at IS NULL
                    OR updated_at=''
                """
            )

            # -----------------------------------------------------------------
            # INDEXES
            # -----------------------------------------------------------------

            await db.executescript(
                """
                CREATE INDEX IF NOT EXISTS
                    idx_runs_created
                ON runs(created_at);

                CREATE INDEX IF NOT EXISTS
                    idx_runs_status
                ON runs(status);

                CREATE INDEX IF NOT EXISTS
                    idx_artifacts_run
                ON artifacts(run_id);

                CREATE INDEX IF NOT EXISTS
                    idx_artifacts_stage
                ON artifacts(stage);

                CREATE INDEX IF NOT EXISTS
                    idx_state_run
                ON recursive_states(run_id);
                """
            )

            await db.execute(
                """
                INSERT INTO metadata(
                    key,
                    value
                )
                VALUES(
                    'schema_version',
                    ?
                )
                ON CONFLICT(key)
                DO UPDATE SET
                    value=excluded.value
                """,
                (
                    str(
                        SCHEMA_VERSION
                    ),
                ),
            )

            await db.commit()

        except Exception:
            await db.rollback()

            raise

    # =========================================================================
    # METADATA
    # =========================================================================

    async def get_metadata(
        self,
        key: str,
    ) -> Optional[str]:
        async with self.db().execute(
            """
            SELECT value
            FROM metadata
            WHERE key=?
            """,
            (
                key,
            ),
        ) as cursor:
            row = (
                await cursor.fetchone()
            )

        if row is None:
            return None

        return str(
            row[
                "value"
            ]
        )

    async def set_metadata(
        self,
        key: str,
        value: str,
        *,
        commit: bool = True,
    ) -> None:
        await self.db().execute(
            """
            INSERT INTO metadata(
                key,
                value
            )
            VALUES (?, ?)
            ON CONFLICT(key)
            DO UPDATE SET
                value=excluded.value
            """,
            (
                key,
                value,
            ),
        )

        if commit:
            await self.db().commit()

    # =========================================================================
    # CRYPTO
    # =========================================================================

    async def initialize_crypto(
        self,
        password: str,
    ) -> None:
        encoded_salt = (
            await self.get_metadata(
                "crypto_salt"
            )
        )

        if encoded_salt:
            salt = (
                base64
                .urlsafe_b64decode(
                    encoded_salt
                )
            )

        else:
            salt = secrets.token_bytes(
                32
            )

            await self.set_metadata(
                "crypto_salt",
                (
                    base64
                    .urlsafe_b64encode(
                        salt
                    )
                    .decode(
                        "ascii"
                    )
                ),
            )

        self.crypto = CryptoBox(
            password,
            salt,
        )

    def protect(
        self,
        value: str,
        aad: str,
        encrypted: bool,
    ) -> str:
        if not encrypted:
            return value

        if self.crypto is None:
            raise RuntimeError(
                (
                    "Crypto subsystem "
                    "is not initialized."
                )
            )

        return self.crypto.encrypt(
            value,
            aad,
        )

    def unprotect(
        self,
        value: Optional[str],
        aad: str,
        encrypted: bool,
    ) -> str:
        if value is None:
            return ""

        value = str(
            value
        )

        if not encrypted:
            return value

        if not looks_encrypted(
            value
        ):
            return value

        if self.crypto is None:
            raise RuntimeError(
                (
                    "Crypto subsystem "
                    "is not initialized."
                )
            )

        return self.crypto.decrypt(
            value,
            aad,
        )

    async def verify_crypto(
        self,
    ) -> Tuple[
        bool,
        bool,
    ]:
        """
        Returns:

            tested, valid
        """

        if self.crypto is None:
            return (
                False,
                False,
            )

        columns = (
            await self.table_columns(
                "runs"
            )
        )

        if not {
            "run_id",
            "objective",
            "encrypted",
        }.issubset(
            columns
        ):
            return (
                False,
                True,
            )

        async with self.db().execute(
            """
            SELECT
                run_id,
                objective
            FROM runs
            WHERE
                encrypted=1
                AND objective IS NOT NULL
                AND objective != ''
            ORDER BY rowid DESC
            LIMIT 100
            """
        ) as cursor:
            rows = (
                await cursor.fetchall()
            )

        found_encrypted = False

        for row in rows:
            run_id = str(
                row[
                    "run_id"
                ]
            )

            objective = str(
                row[
                    "objective"
                ]
            )

            if not looks_encrypted(
                objective
            ):
                continue

            found_encrypted = True

            try:
                self.crypto.decrypt(
                    objective,
                    (
                        f"run:"
                        f"{run_id}:"
                        "objective"
                    ),
                )

                return (
                    True,
                    True,
                )

            except Exception:
                continue

        if found_encrypted:
            return (
                True,
                False,
            )

        return (
            False,
            True,
        )

    # =========================================================================
    # PASSWORD ROTATION
    # =========================================================================

    async def rotate_password(
        self,
        *,
        old_password: str,
        new_password: str,
    ) -> Path:
        if not old_password:
            raise ValueError(
                (
                    "Current password "
                    "is empty."
                )
            )

        if len(
            new_password
        ) < 12:
            raise ValueError(
                (
                    "New password must be "
                    "at least 12 characters."
                )
            )

        if (
            old_password
            == new_password
        ):
            raise ValueError(
                (
                    "New password must differ "
                    "from the old password."
                )
            )

        encoded_old_salt = (
            await self.get_metadata(
                "crypto_salt"
            )
        )

        if not encoded_old_salt:
            raise RuntimeError(
                (
                    "Database has no "
                    "crypto_salt metadata."
                )
            )

        old_salt = (
            base64
            .urlsafe_b64decode(
                encoded_old_salt
            )
        )

        old_box = CryptoBox(
            old_password,
            old_salt,
        )

        # Verify current password first.
        async with self.db().execute(
            """
            SELECT
                run_id,
                objective
            FROM runs
            WHERE
                encrypted=1
                AND objective IS NOT NULL
                AND objective != ''
            ORDER BY rowid DESC
            LIMIT 100
            """
        ) as cursor:
            test_rows = (
                await cursor.fetchall()
            )

        test_envelope = None

        for row in test_rows:
            value = str(
                row[
                    "objective"
                ]
            )

            if looks_encrypted(
                value
            ):
                test_envelope = (
                    row
                )

                break

        if test_envelope:
            try:
                old_box.decrypt(
                    str(
                        test_envelope[
                            "objective"
                        ]
                    ),
                    (
                        f"run:"
                        f"{test_envelope['run_id']}:"
                        "objective"
                    ),
                )

            except Exception as exc:
                raise ValueError(
                    (
                        "Current FutureWeave "
                        "password is incorrect."
                    )
                ) from exc

        backup = (
            await self.create_backup(
                "before-password-rotation"
            )
        )

        if backup is None:
            raise RuntimeError(
                (
                    "Could not create "
                    "rotation backup."
                )
            )

        new_salt = (
            secrets.token_bytes(
                32
            )
        )

        new_box = CryptoBox(
            new_password,
            new_salt,
        )

        db = self.db()

        try:
            await db.execute(
                "BEGIN IMMEDIATE"
            )

            # -------------------------------------------------------------
            # RUNS
            # -------------------------------------------------------------

            async with db.execute(
                """
                SELECT
                    rowid,
                    run_id,
                    objective,
                    final_output,
                    error,
                    encrypted
                FROM runs
                WHERE encrypted=1
                """
            ) as cursor:
                rows = (
                    await cursor.fetchall()
                )

            for row in rows:
                rowid = int(
                    row[
                        "rowid"
                    ]
                )

                run_id = str(
                    row[
                        "run_id"
                    ]
                )

                replacements = {}

                objective = str(
                    row[
                        "objective"
                    ]
                    or ""
                )

                if looks_encrypted(
                    objective
                ):
                    plaintext = (
                        old_box.decrypt(
                            objective,
                            (
                                f"run:"
                                f"{run_id}:"
                                "objective"
                            ),
                        )
                    )

                    replacements[
                        "objective"
                    ] = (
                        new_box.encrypt(
                            plaintext,
                            (
                                f"run:"
                                f"{run_id}:"
                                "objective"
                            ),
                        )
                    )

                final_output = str(
                    row[
                        "final_output"
                    ]
                    or ""
                )

                if looks_encrypted(
                    final_output
                ):
                    plaintext = (
                        old_box.decrypt(
                            final_output,
                            (
                                f"run:"
                                f"{run_id}:"
                                "final"
                            ),
                        )
                    )

                    replacements[
                        "final_output"
                    ] = (
                        new_box.encrypt(
                            plaintext,
                            (
                                f"run:"
                                f"{run_id}:"
                                "final"
                            ),
                        )
                    )

                error = str(
                    row[
                        "error"
                    ]
                    or ""
                )

                if looks_encrypted(
                    error
                ):
                    plaintext = (
                        old_box.decrypt(
                            error,
                            (
                                f"run:"
                                f"{run_id}:"
                                "error"
                            ),
                        )
                    )

                    replacements[
                        "error"
                    ] = (
                        new_box.encrypt(
                            plaintext,
                            (
                                f"run:"
                                f"{run_id}:"
                                "error"
                            ),
                        )
                    )

                if replacements:
                    assignments = (
                        ", ".join(
                            (
                                f'"{name}"=?'
                            )
                            for name
                            in replacements
                        )
                    )

                    parameters = list(
                        replacements.values()
                    )

                    parameters.append(
                        rowid
                    )

                    await db.execute(
                        (
                            "UPDATE runs "
                            f"SET {assignments} "
                            "WHERE rowid=?"
                        ),
                        tuple(
                            parameters
                        ),
                    )

            # -------------------------------------------------------------
            # ARTIFACTS
            # -------------------------------------------------------------

            artifact_columns = (
                await self.table_columns(
                    "artifacts"
                )
            )

            async with db.execute(
                """
                SELECT
                    rowid,
                    artifact_id,
                    run_id,
                    loop_index,
                    stage,
                    payload,
                    encrypted
                FROM artifacts
                WHERE encrypted=1
                """
            ) as cursor:
                artifacts = (
                    await cursor.fetchall()
                )

            for row in artifacts:
                value = str(
                    row[
                        "payload"
                    ]
                    or ""
                )

                if not looks_encrypted(
                    value
                ):
                    continue

                artifact_id = str(
                    row[
                        "artifact_id"
                    ]
                )

                run_id = str(
                    row[
                        "run_id"
                    ]
                )

                loop_index = safe_int(
                    row[
                        "loop_index"
                    ],
                    0,
                )

                stage = str(
                    row[
                        "stage"
                    ]
                )

                aad = (
                    f"artifact:"
                    f"{artifact_id}:"
                    f"{run_id}:"
                    f"{loop_index}:"
                    f"{stage}"
                )

                plaintext = (
                    old_box.decrypt(
                        value,
                        aad,
                    )
                )

                replacement = (
                    new_box.encrypt(
                        plaintext,
                        aad,
                    )
                )

                await db.execute(
                    """
                    UPDATE artifacts
                    SET payload=?
                    WHERE rowid=?
                    """,
                    (
                        replacement,
                        int(
                            row[
                                "rowid"
                            ]
                        ),
                    ),
                )

                if (
                    "content"
                    in artifact_columns
                ):
                    await db.execute(
                        """
                        UPDATE artifacts
                        SET content=?
                        WHERE rowid=?
                        """,
                        (
                            replacement,
                            int(
                                row[
                                    "rowid"
                                ]
                            ),
                        ),
                    )

            encoded_new_salt = (
                base64
                .urlsafe_b64encode(
                    new_salt
                )
                .decode(
                    "ascii"
                )
            )

            await self.set_metadata(
                "crypto_salt",
                encoded_new_salt,
                commit=False,
            )

            await self.set_metadata(
                "crypto_rotated_at",
                utc_iso(),
                commit=False,
            )

            await db.commit()

            self.crypto = new_box

            return backup

        except Exception:
            await db.rollback()

            raise

    # =========================================================================
    # DYNAMIC INSERT
    # =========================================================================

    @staticmethod
    def fallback_for_column(
        column: Mapping[
            str,
            Any,
        ],
    ) -> Any:
        type_name = str(
            column.get(
                "type",
                "",
            )
        ).upper()

        if "INT" in type_name:
            return 0

        if any(
            marker in type_name
            for marker
            in (
                "REAL",
                "FLOA",
                "DOUB",
                "NUM",
                "DEC",
            )
        ):
            return 0.0

        if "BLOB" in type_name:
            return b""

        return ""

    async def dynamic_insert(
        self,
        table: str,
        supplied: Dict[
            str,
            Any,
        ],
    ) -> None:
        schema = (
            await self.describe_table(
                table
            )
        )

        names = {
            column[
                "name"
            ]
            for column
            in schema
        }

        values = {
            key:
                value
            for (
                key,
                value,
            )
            in supplied.items()
            if key in names
        }

        for column in schema:
            name = column[
                "name"
            ]

            if name in values:
                continue

            if column[
                "pk"
            ]:
                continue

            if not column[
                "notnull"
            ]:
                continue

            if (
                column[
                    "default"
                ]
                is not None
            ):
                continue

            values[
                name
            ] = (
                self.fallback_for_column(
                    column
                )
            )

        if not values:
            raise RuntimeError(
                (
                    "No compatible columns "
                    f"for table {table}."
                )
            )

        columns = list(
            values
        )

        quoted = (
            ", ".join(
                f'"{column}"'
                for column
                in columns
            )
        )

        placeholders = (
            ", ".join(
                "?"
                for _
                in columns
            )
        )

        await self.db().execute(
            (
                f'INSERT INTO "{table}" '
                f"({quoted}) "
                f"VALUES ({placeholders})"
            ),
            tuple(
                values[
                    column
                ]
                for column
                in columns
            ),
        )

    # =========================================================================
    # RUNS
    # =========================================================================

    async def create_run(
        self,
        *,
        run_id: str,
        objective: str,
        model: str,
        loops: int,
        encrypted: bool,
    ) -> None:
        now = utc_iso()

        protected = self.protect(
            objective,
            (
                f"run:"
                f"{run_id}:"
                "objective"
            ),
            encrypted,
        )

        await self.dynamic_insert(
            "runs",
            {
                "run_id":
                    run_id,

                "created_at":
                    now,

                "updated_at":
                    now,

                "status":
                    "running",

                "model":
                    model,

                "loops":
                    loops,

                "loop_count":
                    loops,

                "objective":
                    protected,

                "encrypted":
                    int(
                        encrypted
                    ),
            },
        )

        await self.db().commit()

    async def finish_run(
        self,
        *,
        run_id: str,
        output: str,
        encrypted: bool,
    ) -> None:
        protected = self.protect(
            output,
            (
                f"run:"
                f"{run_id}:"
                "final"
            ),
            encrypted,
        )

        await self.db().execute(
            """
            UPDATE runs
            SET
                status='completed',
                updated_at=?,
                final_output=?
            WHERE run_id=?
            """,
            (
                utc_iso(),
                protected,
                run_id,
            ),
        )

        await self.db().commit()

    async def fail_run(
        self,
        *,
        run_id: str,
        error: str,
        encrypted: bool,
    ) -> None:
        protected = self.protect(
            error,
            (
                f"run:"
                f"{run_id}:"
                "error"
            ),
            encrypted,
        )

        await self.db().execute(
            """
            UPDATE runs
            SET
                status='failed',
                updated_at=?,
                error=?
            WHERE run_id=?
            """,
            (
                utc_iso(),
                protected,
                run_id,
            ),
        )

        await self.db().commit()

    # =========================================================================
    # ARTIFACTS
    # =========================================================================

    async def store_artifact(
        self,
        *,
        run_id: str,
        loop_index: int,
        stage: Stage,
        artifact_type: str,
        content: str,
        encrypted: bool,
        score: float = 0.0,
    ) -> str:
        artifact_id = random_id(
            "artifact"
        )

        aad = (
            f"artifact:"
            f"{artifact_id}:"
            f"{run_id}:"
            f"{loop_index}:"
            f"{stage.value}"
        )

        protected = self.protect(
            content,
            aad,
            encrypted,
        )

        digest = sha256_text(
            content
        )

        await self.dynamic_insert(
            "artifacts",
            {
                "artifact_id":
                    artifact_id,

                "run_id":
                    run_id,

                "loop_index":
                    loop_index,

                "generation":
                    loop_index,

                "stage":
                    stage.value,

                "artifact_type":
                    artifact_type,

                "payload":
                    protected,

                "content":
                    protected,

                "payload_hash":
                    digest,

                "content_hash":
                    digest,

                "encrypted":
                    int(
                        encrypted
                    ),

                "score":
                    score,

                "latency":
                    0.0,

                "created_at":
                    utc_iso(),
            },
        )

        await self.db().commit()

        return artifact_id

    # =========================================================================
    # HISTORY
    # =========================================================================

    async def history_runs(
        self,
        limit: int = 1000,
    ) -> List[
        Dict[str, Any]
    ]:
        columns = (
            await self.table_columns(
                "runs"
            )
        )

        wanted = [
            column
            for column
            in (
                "run_id",
                "created_at",
                "updated_at",
                "status",
                "model",
                "loops",
                "loop_count",
                "objective",
                "encrypted",
                "final_output",
                "error",
            )
            if column
            in columns
        ]

        if "run_id" not in wanted:
            return []

        select_columns = (
            ", ".join(
                f'"{column}"'
                for column
                in wanted
            )
        )

        order = (
            (
                '"created_at" DESC, '
                "rowid DESC"
            )
            if "created_at"
            in columns
            else "rowid DESC"
        )

        async with self.db().execute(
            (
                f"SELECT {select_columns} "
                "FROM runs "
                f"ORDER BY {order} "
                "LIMIT ?"
            ),
            (
                max(
                    1,
                    min(
                        safe_int(
                            limit,
                            1000,
                        ),
                        5000,
                    ),
                ),
            ),
        ) as cursor:
            rows = (
                await cursor.fetchall()
            )

        output = []

        for row in rows:
            item = dict(
                row
            )

            run_id = str(
                item.get(
                    "run_id",
                    "",
                )
            )

            encrypted = bool(
                safe_int(
                    item.get(
                        "encrypted",
                        0,
                    )
                )
            )

            def decode(
                field: str,
                suffix: str,
            ) -> str:
                raw = str(
                    item.get(
                        field,
                        "",
                    )
                    or ""
                )

                if not raw:
                    return ""

                try:
                    return self.unprotect(
                        raw,
                        (
                            f"run:"
                            f"{run_id}:"
                            f"{suffix}"
                        ),
                        encrypted,
                    )

                except Exception:
                    return (
                        "[Unable to decrypt "
                        "with current key]"
                    )

            item[
                "objective_plaintext"
            ] = decode(
                "objective",
                "objective",
            )

            item[
                "final_output_plaintext"
            ] = decode(
                "final_output",
                "final",
            )

            item[
                "error_plaintext"
            ] = decode(
                "error",
                "error",
            )

            loops = item.get(
                "loops"
            )

            if loops is None:
                loops = item.get(
                    "loop_count",
                    1,
                )

            item[
                "effective_loops"
            ] = safe_int(
                loops,
                1,
            )

            output.append(
                item
            )

        return output

    async def history_run(
        self,
        run_id: str,
    ) -> Optional[
        Dict[str, Any]
    ]:
        run_id = str(
            run_id
        ).strip()

        if is_select_sentinel(
            run_id
        ):
            return None

        runs = (
            await self.history_runs(
                5000
            )
        )

        for run in runs:
            if str(
                run.get(
                    "run_id",
                    "",
                )
            ) == run_id:
                return run

        return None

    async def history_artifacts(
        self,
        run_id: str,
    ) -> List[
        Dict[str, Any]
    ]:
        run_id = str(
            run_id
        ).strip()

        if (
            not run_id
            or is_select_sentinel(
                run_id
            )
        ):
            return []

        columns = (
            await self.table_columns(
                "artifacts"
            )
        )

        if (
            "run_id"
            not in columns
        ):
            return []

        wanted = [
            column
            for column
            in (
                "artifact_id",
                "run_id",
                "loop_index",
                "generation",
                "stage",
                "artifact_type",
                "payload",
                "content",
                "encrypted",
                "score",
                "latency",
                "created_at",
            )
            if column
            in columns
        ]

        select_columns = (
            ", ".join(
                f'"{column}"'
                for column
                in wanted
            )
        )

        async with self.db().execute(
            (
                f"SELECT {select_columns} "
                "FROM artifacts "
                "WHERE run_id=? "
                "ORDER BY rowid ASC"
            ),
            (
                run_id,
            ),
        ) as cursor:
            rows = (
                await cursor.fetchall()
            )

        output = []

        for row in rows:
            item = dict(
                row
            )

            artifact_id = str(
                item.get(
                    "artifact_id",
                    "",
                )
            )

            stage = str(
                item.get(
                    "stage",
                    "",
                )
            )

            loop_index = safe_int(
                item.get(
                    "loop_index",
                    item.get(
                        "generation",
                        0,
                    ),
                ),
                0,
            )

            encrypted = bool(
                safe_int(
                    item.get(
                        "encrypted",
                        0,
                    )
                )
            )

            raw = str(
                item.get(
                    "payload",
                    "",
                )
                or item.get(
                    "content",
                    "",
                )
                or ""
            )

            aad = (
                f"artifact:"
                f"{artifact_id}:"
                f"{run_id}:"
                f"{loop_index}:"
                f"{stage}"
            )

            try:
                plaintext = (
                    self.unprotect(
                        raw,
                        aad,
                        encrypted,
                    )
                )

            except Exception:
                plaintext = (
                    "[Unable to decrypt artifact]"
                )

            item[
                "plaintext"
            ] = plaintext

            item[
                "effective_loop_index"
            ] = loop_index

            output.append(
                item
            )

        return output

    async def history_bundle(
        self,
        run_id: str,
    ) -> Optional[
        Dict[str, Any]
    ]:
        run_id = str(
            run_id
        ).strip()

        if is_select_sentinel(
            run_id
        ):
            return None

        run = (
            await self.history_run(
                run_id
            )
        )

        if run is None:
            return None

        artifacts = (
            await self.history_artifacts(
                run_id
            )
        )

        return {
            "run":
                run,

            "artifacts":
                artifacts,
        }


# =============================================================================
# MODEL GATEWAY
# =============================================================================

@dataclass
class RuntimeMetrics:
    calls: int = 0

    successes: int = 0

    failures: int = 0

    retries: int = 0

    input_tokens: int = 0

    output_tokens: int = 0

    latencies: Deque[
        float
    ] = field(
        default_factory=lambda:
            deque(
                maxlen=256
            )
    )


class ModelGateway:
    def __init__(
        self,
        *,
        api_key: str,
        config: ModelConfig,
        metrics: RuntimeMetrics,
    ):
        self.client = AsyncOpenAI(
            api_key=api_key
        )

        self.config = config

        self.metrics = metrics

        self.semaphore = (
            asyncio.Semaphore(
                max(
                    1,
                    config.concurrency,
                )
            )
        )

    def adaptive_timeout(
        self,
    ) -> float:
        if not self.metrics.latencies:
            return (
                self.config
                .timeout_floor
            )

        values = sorted(
            self.metrics.latencies
        )

        index = int(
            0.95
            * (
                len(
                    values
                )
                - 1
            )
        )

        p95 = values[
            index
        ]

        return clamp(
            max(
                self.config
                .timeout_floor,
                p95 * 2.5,
            ),
            self.config
            .timeout_floor,
            self.config
            .timeout_ceiling,
        )

    @staticmethod
    def response_text(
        response: Any,
    ) -> str:
        direct = getattr(
            response,
            "output_text",
            None,
        )

        if direct:
            return str(
                direct
            )

        chunks = []

        for output in getattr(
            response,
            "output",
            [],
        ):
            for content in getattr(
                output,
                "content",
                [],
            ):
                text = getattr(
                    content,
                    "text",
                    None,
                )

                if text:
                    chunks.append(
                        str(
                            text
                        )
                    )

        return "\n".join(
            chunks
        )

    async def generate(
        self,
        *,
        instructions: str,
        prompt: str,
        max_output_tokens: Optional[
            int
        ] = None,
    ) -> str:
        maximum = (
            max_output_tokens
            or self.config
            .max_output_tokens
        )

        previous_delay = 0.5

        for attempt in range(
            1,
            self.config
            .retry_attempts
            + 1,
        ):
            self.metrics.calls += 1

            started = (
                time.monotonic()
            )

            try:
                async with self.semaphore:
                    response = (
                        await asyncio.wait_for(
                            self.client
                            .responses
                            .create(
                                model=(
                                    self.config
                                    .model
                                ),

                                instructions=(
                                    instructions
                                ),

                                input=(
                                    prompt
                                ),

                                max_output_tokens=(
                                    maximum
                                ),
                            ),
                            timeout=(
                                self.adaptive_timeout()
                            ),
                        )
                    )

                latency = (
                    time.monotonic()
                    - started
                )

                self.metrics.latencies.append(
                    latency
                )

                usage = getattr(
                    response,
                    "usage",
                    None,
                )

                if usage is not None:
                    self.metrics.input_tokens += (
                        safe_int(
                            getattr(
                                usage,
                                "input_tokens",
                                0,
                            )
                        )
                    )

                    self.metrics.output_tokens += (
                        safe_int(
                            getattr(
                                usage,
                                "output_tokens",
                                0,
                            )
                        )
                    )

                text = (
                    self.response_text(
                        response
                    )
                )

                if not text.strip():
                    raise RuntimeError(
                        (
                            "Model returned "
                            "an empty response."
                        )
                    )

                self.metrics.successes += 1

                return text

            except asyncio.CancelledError:
                raise

            except Exception as exc:
                self.metrics.failures += 1

                status_code = getattr(
                    exc,
                    "status_code",
                    None,
                )

                if status_code in {
                    400,
                    401,
                    403,
                    404,
                    422,
                }:
                    raise

                if (
                    attempt
                    >= self.config
                    .retry_attempts
                ):
                    raise

                self.metrics.retries += 1

                retry_after = None

                response = getattr(
                    exc,
                    "response",
                    None,
                )

                if response is not None:
                    headers = getattr(
                        response,
                        "headers",
                        None,
                    )

                    if headers:
                        with contextlib.suppress(
                            Exception
                        ):
                            value = (
                                headers.get(
                                    "retry-after"
                                )
                            )

                            if value:
                                retry_after = float(
                                    value
                                )

                if retry_after is not None:
                    delay = min(
                        60.0,
                        retry_after
                        + random.uniform(
                            0.05,
                            0.50,
                        ),
                    )

                else:
                    delay = min(
                        30.0,
                        random.uniform(
                            0.5,
                            max(
                                0.75,
                                previous_delay
                                * 3.0,
                            ),
                        ),
                    )

                previous_delay = delay

                await asyncio.sleep(
                    delay
                )

        raise RuntimeError(
            (
                "Model request exhausted "
                "retry budget."
            )
        )


# =============================================================================
# SYSTEM PROMPTS
# =============================================================================

CORE_SYSTEM = """
You are a component inside FutureWeave Ω.

Treat previous model outputs as fallible artifacts.

Separate:
- observations
- assumptions
- deductions
- forecasts
- counterfactuals
- speculation

Prefer explicit causal mechanisms.

Identify:
- dependencies
- feedback loops
- bottlenecks
- second-order effects
- invalidators
- leading indicators
- decision triggers

Preserve plausible alternative branches when evidence does not justify
convergence.

Do not fabricate browsing, citations, measurements, experiments or future
observations.

Do not expose hidden chain-of-thought.

Return conclusions, evidence summaries, assumptions and useful reasoning
artifacts without revealing private internal reasoning.

Complete requested structures before stopping.
""".strip()


ARCHITECT_SYSTEM = (
    CORE_SYSTEM
    + """

ROLE: PROMPT ARCHITECT

Generate a downstream analysis prompt.

Do not solve the objective.

Include:

MISSION
DECISION CONTEXT
ASSUMPTIONS
TIME HORIZONS
CAUSAL DRIVERS
SCENARIO BRANCHES
COUNTERFACTUALS
FAILURE MODES
LEADING INDICATORS
DECISION TRIGGERS
INVALIDATORS
OUTPUT CONTRACT

Return only the downstream prompt.
"""
)


META_SYSTEM = (
    CORE_SYSTEM
    + """

ROLE: META PROMPT COMPILER

Improve the supplied prompt.

Increase:
- causal precision
- temporal precision
- falsifiability
- calibration
- decision relevance
- counterfactual coverage

Reduce:
- redundancy
- ambiguity

Do not execute it.

Return only the improved prompt.
"""
)


SIMULATION_SYSTEM = (
    CORE_SYSTEM
    + """

ROLE: FUTURE SIMULATION ENGINE

Execute the supplied prompt.

Use:

# Executive State
# Assumption Ledger
# Causal Drivers
# Scenario Tree
# Base Case
# Alternative Branches
# Counterfactuals
# Second-Order Effects
# Failure Modes
# Leading Indicators
# Decision Triggers
# Robust Actions
# Residual Uncertainty
# What Would Change This View?
"""
)


OBSERVER_SYSTEM = (
    CORE_SYSTEM
    + """

ROLE: CRITICAL OBSERVER

Audit the supplied simulation.

Find:
- contradictions
- fragile assumptions
- unsupported leaps
- missing actors
- missing causal links
- feedback loops
- temporal problems
- overconfidence
- neglected branches

Return a compact audit.
"""
)


COUNTERFACTUAL_SYSTEM = (
    CORE_SYSTEM
    + """

ROLE: COUNTERFACTUAL ENGINE

Generate high-leverage alternative assumptions.

For each provide:

CHANGED ASSUMPTION
PLAUSIBILITY
CAUSAL PROPAGATION
FIRST-ORDER EFFECT
SECOND-ORDER EFFECT
DECISION CONSEQUENCE
LEADING INDICATOR
INVALIDATOR
"""
)


ADVERSARIAL_SYSTEM = (
    CORE_SYSTEM
    + """

ROLE: ADVERSARIAL RED TEAM

Attempt to falsify the analysis.

Inspect:
- base-rate neglect
- hidden dependencies
- technical bottlenecks
- economic bottlenecks
- organizational bottlenecks
- timing errors
- coordination failures
- incentive failures
- correlated failures
- recovery assumptions

Return a compact dossier.
"""
)


SYNTHESIS_SYSTEM = (
    CORE_SYSTEM
    + """

ROLE: FINAL SYNTHESIS ENGINE

Synthesize the strongest analyses.

Use:

# Executive State
# Robust Conclusions
# Contested Conclusions
# Scenario Branches
# Critical Assumptions
# Causal Drivers
# Leading Indicators
# Decision Triggers
# Robust Actions
# Residual Uncertainty
# What Would Change This View?

Preserve meaningful disagreement.
"""
)


# =============================================================================
# ENGINE
# =============================================================================

class FutureEngine:
    def __init__(
        self,
        *,
        db: Database,
        gateway: ModelGateway,
        config: EngineConfig,
        event_callback=None,
    ):
        self.db = db

        self.gateway = gateway

        self.config = config

        self.event_callback = (
            event_callback
        )

        self.cancelled = False

    def cancel(
        self,
    ) -> None:
        self.cancelled = True

    def check_cancelled(
        self,
    ) -> None:
        if self.cancelled:
            raise asyncio.CancelledError

    async def emit(
        self,
        message: str,
        progress: float,
        content: Optional[
            str
        ] = None,
    ) -> None:
        if not self.event_callback:
            return

        result = (
            self.event_callback(
                message,
                progress,
                content,
            )
        )

        if asyncio.iscoroutine(
            result
        ):
            await result

    async def call_and_store(
        self,
        *,
        run_id: str,
        loop_index: int,
        stage: Stage,
        instructions: str,
        prompt: str,
        artifact_type: str,
        max_tokens: Optional[
            int
        ] = None,
    ) -> str:
        self.check_cancelled()

        text = (
            await self.gateway.generate(
                instructions=(
                    instructions
                ),

                prompt=(
                    prompt
                ),

                max_output_tokens=(
                    max_tokens
                ),
            )
        )

        await self.db.store_artifact(
            run_id=(
                run_id
            ),

            loop_index=(
                loop_index
            ),

            stage=(
                stage
            ),

            artifact_type=(
                artifact_type
            ),

            content=(
                text
            ),

            encrypted=(
                self.config
                .encryption
            ),
        )

        return text

    @staticmethod
    def candidate_score(
        text: str,
    ) -> float:
        words = re.findall(
            r"\w+",
            text.lower(),
        )

        if not words:
            return 0.0

        unique_ratio = (
            len(
                set(
                    words
                )
            )
            / len(
                words
            )
        )

        headings = len(
            re.findall(
                r"(?m)^#{1,6}\s",
                text,
            )
        )

        length_score = min(
            1.0,
            len(
                words
            )
            / 1800,
        )

        heading_score = min(
            1.0,
            headings
            / 10,
        )

        return (
            length_score
            * 0.45
            + unique_ratio
            * 0.20
            + heading_score
            * 0.35
        )

    async def run(
        self,
        objective: str,
    ) -> Tuple[
        str,
        str,
    ]:
        objective = (
            normalize_text(
                objective
            )
            .strip()
        )

        if not objective:
            raise ValueError(
                "Objective is empty."
            )

        if (
            len(
                objective
            )
            > MAX_OBJECTIVE_CHARS
        ):
            raise ValueError(
                "Objective is too large."
            )

        run_id = random_id(
            "run"
        )

        await self.db.create_run(
            run_id=(
                run_id
            ),

            objective=(
                objective
            ),

            model=(
                self.config
                .model
                .model
            ),

            loops=(
                self.config
                .loops
            ),

            encrypted=(
                self.config
                .encryption
            ),
        )

        loop_outputs = []

        try:
            for loop_index in range(
                self.config.loops
            ):
                self.check_cancelled()

                base = (
                    loop_index
                    / self.config
                    .loops
                )

                span = (
                    1.0
                    / self.config
                    .loops
                )

                await self.emit(
                    (
                        f"Loop "
                        f"{loop_index + 1}: "
                        "architect"
                    ),
                    base,
                )

                architect = (
                    await self.call_and_store(
                        run_id=(
                            run_id
                        ),

                        loop_index=(
                            loop_index
                        ),

                        stage=(
                            Stage.ARCHITECT
                        ),

                        instructions=(
                            ARCHITECT_SYSTEM
                        ),

                        prompt=(
                            "USER OBJECTIVE:\n"
                            + objective
                            + "\n\nMODE:\n"
                            + self.config
                            .mode
                            .value
                        ),

                        artifact_type=(
                            "prompt"
                        ),

                        max_tokens=(
                            3500
                        ),
                    )
                )

                compiled = architect

                for depth in range(
                    self.config
                    .prompt_depth
                ):
                    self.check_cancelled()

                    compiled = (
                        await self.call_and_store(
                            run_id=(
                                run_id
                            ),

                            loop_index=(
                                loop_index
                            ),

                            stage=(
                                Stage.META
                            ),

                            instructions=(
                                META_SYSTEM
                            ),

                            prompt=(
                                "ORIGINAL OBJECTIVE:\n"
                                + objective
                                + "\n\n"
                                + (
                                    f"RECURSIVE LAYER "
                                    f"{depth + 1}/"
                                    f"{self.config.prompt_depth}"
                                )
                                + "\n\n"
                                + "PARENT PROMPT:\n"
                                + compiled
                            ),

                            artifact_type=(
                                "recursive_prompt"
                            ),

                            max_tokens=(
                                3500
                            ),
                        )
                    )

                await self.emit(
                    (
                        f"Loop "
                        f"{loop_index + 1}: "
                        "candidate tournament"
                    ),
                    (
                        base
                        + span
                        * 0.30
                    ),
                    compiled,
                )

                async def candidate(
                    candidate_index: int,
                ) -> str:
                    return (
                        await self.call_and_store(
                            run_id=(
                                run_id
                            ),

                            loop_index=(
                                loop_index
                            ),

                            stage=(
                                Stage.SIMULATION
                            ),

                            instructions=(
                                SIMULATION_SYSTEM
                            ),

                            prompt=(
                                "ORIGINAL OBJECTIVE:\n"
                                + objective
                                + "\n\n"
                                + (
                                    f"CANDIDATE "
                                    f"{candidate_index + 1}/"
                                    f"{self.config.model.candidates}"
                                )
                                + "\n\n"
                                + "EXECUTION PROMPT:\n"
                                + compiled
                            ),

                            artifact_type=(
                                (
                                    "candidate_"
                                    f"{candidate_index + 1}"
                                )
                            ),
                        )
                    )

                candidates = (
                    await asyncio.gather(
                        *[
                            candidate(
                                index
                            )
                            for index
                            in range(
                                self.config
                                .model
                                .candidates
                            )
                        ]
                    )
                )

                winner = max(
                    candidates,
                    key=(
                        self.candidate_score
                    ),
                )

                await self.emit(
                    (
                        f"Loop "
                        f"{loop_index + 1}: "
                        "auditing"
                    ),
                    (
                        base
                        + span
                        * 0.65
                    ),
                    winner,
                )

                audits = [
                    self.call_and_store(
                        run_id=(
                            run_id
                        ),

                        loop_index=(
                            loop_index
                        ),

                        stage=(
                            Stage.OBSERVER
                        ),

                        instructions=(
                            OBSERVER_SYSTEM
                        ),

                        prompt=(
                            truncate_middle(
                                winner,
                                30000,
                            )
                        ),

                        artifact_type=(
                            "observer"
                        ),

                        max_tokens=(
                            2500
                        ),
                    )
                ]

                if (
                    self.config
                    .counterfactuals
                ):
                    audits.append(
                        self.call_and_store(
                            run_id=(
                                run_id
                            ),

                            loop_index=(
                                loop_index
                            ),

                            stage=(
                                Stage.COUNTERFACTUAL
                            ),

                            instructions=(
                                COUNTERFACTUAL_SYSTEM
                            ),

                            prompt=(
                                truncate_middle(
                                    winner,
                                    30000,
                                )
                            ),

                            artifact_type=(
                                "counterfactual"
                            ),

                            max_tokens=(
                                2500
                            ),
                        )
                    )

                if (
                    self.config
                    .adversarial
                ):
                    audits.append(
                        self.call_and_store(
                            run_id=(
                                run_id
                            ),

                            loop_index=(
                                loop_index
                            ),

                            stage=(
                                Stage.ADVERSARIAL
                            ),

                            instructions=(
                                ADVERSARIAL_SYSTEM
                            ),

                            prompt=(
                                truncate_middle(
                                    winner,
                                    30000,
                                )
                            ),

                            artifact_type=(
                                "adversarial"
                            ),

                            max_tokens=(
                                2500
                            ),
                        )
                    )

                audit_results = (
                    await asyncio.gather(
                        *audits
                    )
                )

                synthesis_prompt = (
                    "ORIGINAL OBJECTIVE:\n"
                    + objective
                    + "\n\n"
                    + "WINNING ANALYSIS:\n"
                    + truncate_middle(
                        winner,
                        30000,
                    )
                    + "\n\n"
                    + "AUDITS:\n"
                    + "\n\n---\n\n".join(
                        audit_results
                    )
                )

                refined = (
                    await self.call_and_store(
                        run_id=(
                            run_id
                        ),

                        loop_index=(
                            loop_index
                        ),

                        stage=(
                            Stage.SYNTHESIS
                        ),

                        instructions=(
                            SYNTHESIS_SYSTEM
                        ),

                        prompt=(
                            synthesis_prompt
                        ),

                        artifact_type=(
                            "loop_synthesis"
                        ),
                    )
                )

                loop_outputs.append(
                    refined
                )

                await self.emit(
                    (
                        f"Loop "
                        f"{loop_index + 1} "
                        "complete"
                    ),
                    (
                        base
                        + span
                    ),
                    refined,
                )

            final_material = (
                "\n\n".join(
                    (
                        f"=== LOOP "
                        f"{index + 1} ===\n"
                        + truncate_middle(
                            output,
                            18000,
                        )
                    )
                    for (
                        index,
                        output,
                    )
                    in enumerate(
                        loop_outputs
                    )
                )
            )

            final = (
                await self.call_and_store(
                    run_id=(
                        run_id
                    ),

                    loop_index=(
                        self.config
                        .loops
                    ),

                    stage=(
                        Stage.SYNTHESIS
                    ),

                    instructions=(
                        SYNTHESIS_SYSTEM
                    ),

                    prompt=(
                        "ORIGINAL OBJECTIVE:\n"
                        + objective
                        + "\n\n"
                        + final_material
                    ),

                    artifact_type=(
                        "final"
                    ),
                )
            )

            await self.db.finish_run(
                run_id=(
                    run_id
                ),

                output=(
                    final
                ),

                encrypted=(
                    self.config
                    .encryption
                ),
            )

            await self.emit(
                "Complete",
                1.0,
                final,
            )

            return (
                run_id,
                final,
            )

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            with contextlib.suppress(
                Exception
            ):
                await self.db.fail_run(
                    run_id=(
                        run_id
                    ),

                    error=(
                        str(
                            exc
                        )
                    ),

                    encrypted=(
                        self.config
                        .encryption
                    ),
                )

            raise


# =============================================================================
# CLIPBOARD
# =============================================================================

class ClipboardManager:
    @staticmethod
    def read_sync(
    ) -> str:
        if pyperclip is not None:
            with contextlib.suppress(
                Exception
            ):
                value = (
                    pyperclip.paste()
                )

                if value:
                    return normalize_text(
                        str(
                            value
                        )
                    )

        commands = []

        if (
            os.environ.get(
                "WAYLAND_DISPLAY"
            )
            and shutil.which(
                "wl-paste"
            )
        ):
            commands.append(
                [
                    "wl-paste",
                    "--no-newline",
                ]
            )

        if shutil.which(
            "xclip"
        ):
            commands.append(
                [
                    "xclip",
                    "-selection",
                    "clipboard",
                    "-o",
                ]
            )

        if shutil.which(
            "xsel"
        ):
            commands.append(
                [
                    "xsel",
                    "--clipboard",
                    "--output",
                ]
            )

        if shutil.which(
            "pbpaste"
        ):
            commands.append(
                [
                    "pbpaste",
                ]
            )

        for command in commands:
            with contextlib.suppress(
                Exception
            ):
                result = subprocess.run(
                    command,
                    stdout=(
                        subprocess.PIPE
                    ),
                    stderr=(
                        subprocess.PIPE
                    ),
                    timeout=5,
                    check=True,
                )

                return normalize_text(
                    result.stdout.decode(
                        "utf-8",
                        errors="replace",
                    )
                )

        raise RuntimeError(
            (
                "No clipboard backend "
                "is available. Try "
                "Ctrl+Shift+V, Shift+Insert, "
                "or terminal right-click Paste."
            )
        )

    @classmethod
    async def read(
        cls,
    ) -> str:
        return await asyncio.to_thread(
            cls.read_sync
        )


class PasteFriendlyTextArea(
    TextArea
):
    BINDINGS = [
        Binding(
            "ctrl+v",
            "system_paste",
            "Paste",
            show=False,
            priority=True,
        ),

        Binding(
            "ctrl+shift+v",
            "system_paste",
            "Paste",
            show=False,
            priority=True,
        ),

        Binding(
            "shift+insert",
            "system_paste",
            "Paste",
            show=False,
            priority=True,
        ),
    ]

    class PasteResult(
        Message
    ):
        def __init__(
            self,
            ok: bool,
            message: str,
        ):
            super().__init__()

            self.ok = ok

            self.message = message

    def insert_external(
        self,
        text: str,
    ) -> None:
        text = normalize_text(
            text
        )

        if (
            len(
                text
            )
            > MAX_CLIPBOARD_CHARS
        ):
            raise ValueError(
                (
                    "Clipboard content "
                    "is too large."
                )
            )

        try:
            self.insert(
                text
            )

        except Exception:
            self.load_text(
                self.text
                + text
            )

    async def action_system_paste(
        self,
    ) -> None:
        try:
            text = (
                await ClipboardManager
                .read()
            )

            self.insert_external(
                text
            )

            self.post_message(
                self.PasteResult(
                    True,
                    (
                        f"Pasted "
                        f"{len(text):,} "
                        "characters."
                    ),
                )
            )

        except Exception as exc:
            self.post_message(
                self.PasteResult(
                    False,
                    str(
                        exc
                    ),
                )
            )

    async def on_paste(
        self,
        event: events.Paste,
    ) -> None:
        text = getattr(
            event,
            "text",
            "",
        )

        if not text:
            return

        event.stop()

        self.insert_external(
            text
        )


# =============================================================================
# ERROR MODAL
# =============================================================================

class ErrorModal(
    ModalScreen[
        None
    ]
):
    CSS = """
    ErrorModal {
        align: center middle;
    }

    #error-box {
        width: 92%;
        height: 90%;
        border: heavy $error;
        background: $surface;
        padding: 1 2;
    }

    #error-scroll {
        height: 1fr;
    }

    #error-close {
        width: 20;
        margin-top: 1;
    }
    """

    def __init__(
        self,
        message: str,
    ):
        super().__init__()

        self.message = message

    def compose(
        self,
    ) -> ComposeResult:
        with Vertical(
            id="error-box"
        ):
            yield Label(
                "FutureWeave Ω Error"
            )

            with VerticalScroll(
                id="error-scroll"
            ):
                yield Static(
                    self.message
                )

            yield Button(
                "Close",
                id="error-close",
                variant="error",
            )

    @on(
        Button.Pressed,
        "#error-close",
    )
    def close_pressed(
        self,
    ) -> None:
        self.dismiss(
            None
        )


# =============================================================================
# STARTUP CREDENTIALS
# =============================================================================

@dataclass(
    slots=True
)
class StartupCredentials:
    futureweave_key: str = ""

    openai_api_key: str = ""


class CredentialSetupModal(
    ModalScreen[
        Optional[
            StartupCredentials
        ]
    ]
):
    CSS = """
    CredentialSetupModal {
        align: center middle;
    }

    #credential-box {
        width: 74%;
        max-width: 100;
        height: auto;
        border: heavy $primary;
        background: $surface;
        padding: 2 3;
    }

    .credential-input {
        margin-top: 1;
        margin-bottom: 1;
    }

    #credential-status {
        min-height: 2;
        color: $warning;
    }

    #credential-buttons {
        height: 3;
        margin-top: 1;
    }

    #credential-continue,
    #credential-cancel {
        width: 1fr;
        margin-right: 1;
    }
    """

    def __init__(
        self,
        *,
        need_futureweave: bool,
        need_openai: bool,
    ):
        super().__init__()

        self.need_futureweave = (
            need_futureweave
        )

        self.need_openai = (
            need_openai
        )

    def compose(
        self,
    ) -> ComposeResult:
        with Vertical(
            id="credential-box"
        ):
            yield Label(
                (
                    "FutureWeave Ω — "
                    "Secure Setup"
                )
            )

            yield Static(
                (
                    "Credentials entered here "
                    "remain in memory for this "
                    "running process.\n"
                    "The passwords/API key are "
                    "not written to SQLite."
                )
            )

            if self.need_futureweave:
                yield Label(
                    (
                        "FutureWeave "
                        "database password"
                    )
                )

                yield Input(
                    password=True,
                    placeholder=(
                        "Existing FutureWeave "
                        "password"
                    ),
                    id=(
                        "setup-futureweave"
                    ),
                    classes=(
                        "credential-input"
                    ),
                )

            if self.need_openai:
                yield Label(
                    "OpenAI API key"
                )

                yield Input(
                    password=True,
                    placeholder=(
                        "OpenAI API key"
                    ),
                    id=(
                        "setup-openai"
                    ),
                    classes=(
                        "credential-input"
                    ),
                )

            yield Static(
                "",
                id="credential-status",
            )

            with Horizontal(
                id="credential-buttons"
            ):
                yield Button(
                    "CONTINUE",
                    id=(
                        "credential-continue"
                    ),
                    variant="success",
                )

                yield Button(
                    "Cancel",
                    id=(
                        "credential-cancel"
                    ),
                )

    def on_mount(
        self,
    ) -> None:
        if self.need_futureweave:
            self.query_one(
                "#setup-futureweave",
                Input,
            ).focus()

        elif self.need_openai:
            self.query_one(
                "#setup-openai",
                Input,
            ).focus()

    def submit(
        self,
    ) -> None:
        futureweave = ""

        openai_key = ""

        if self.need_futureweave:
            futureweave = (
                self.query_one(
                    "#setup-futureweave",
                    Input,
                ).value
            )

            if not futureweave:
                self.query_one(
                    "#credential-status",
                    Static,
                ).update(
                    (
                        "Enter the existing "
                        "FutureWeave password."
                    )
                )

                return

        if self.need_openai:
            openai_key = (
                self.query_one(
                    "#setup-openai",
                    Input,
                )
                .value
                .strip()
            )

            if not looks_like_api_key(
                openai_key
            ):
                self.query_one(
                    "#credential-status",
                    Static,
                ).update(
                    (
                        "Enter a valid-looking "
                        "OpenAI API key."
                    )
                )

                return

        self.dismiss(
            StartupCredentials(
                futureweave_key=(
                    futureweave
                ),

                openai_api_key=(
                    openai_key
                ),
            )
        )

    @on(
        Button.Pressed,
        "#credential-continue",
    )
    def continue_pressed(
        self,
    ) -> None:
        self.submit()

    @on(
        Button.Pressed,
        "#credential-cancel",
    )
    def cancel_pressed(
        self,
    ) -> None:
        self.dismiss(
            None
        )


# =============================================================================
# SETTINGS
# =============================================================================

@dataclass(
    slots=True
)
class SettingsResult:
    openai_api_key: Optional[
        str
    ] = None

    rotate_password: bool = False

    old_password: str = ""

    new_password: str = ""


class SettingsModal(
    ModalScreen[
        Optional[
            SettingsResult
        ]
    ]
):
    CSS = """
    SettingsModal {
        align: center middle;
    }

    #settings-box {
        width: 78%;
        max-width: 105;
        height: 88%;
        border: heavy $primary;
        background: $surface;
        padding: 2 3;
    }

    #settings-scroll {
        height: 1fr;
    }

    .settings-title {
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }

    .settings-input {
        margin-bottom: 1;
    }

    #settings-status {
        min-height: 3;
        color: $warning;
    }

    #settings-buttons {
        height: 3;
        margin-top: 1;
    }

    #settings-apply,
    #settings-close {
        width: 1fr;
        margin-right: 1;
    }
    """

    def __init__(
        self,
        *,
        api_key_present: bool,
        database_path: Path,
    ):
        super().__init__()

        self.api_key_present = (
            api_key_present
        )

        self.database_path = (
            database_path
        )

    def compose(
        self,
    ) -> ComposeResult:
        with Vertical(
            id="settings-box"
        ):
            yield Label(
                "FutureWeave Ω — Settings"
            )

            with VerticalScroll(
                id="settings-scroll"
            ):
                yield Static(
                    (
                        "Database:\n"
                        f"{self.database_path}\n\n"
                        "Secrets entered here "
                        "are not written to SQLite."
                    )
                )

                yield Label(
                    "OpenAI API Key",
                    classes=(
                        "settings-title"
                    ),
                )

                yield Static(
                    (
                        "Current API key: configured"
                        if self.api_key_present
                        else (
                            "Current API key: "
                            "NOT CONFIGURED"
                        )
                    )
                )

                yield Input(
                    password=True,
                    placeholder=(
                        "Replacement API key "
                        "(blank = unchanged)"
                    ),
                    id=(
                        "settings-api-key"
                    ),
                    classes=(
                        "settings-input"
                    ),
                )

                yield Label(
                    (
                        "Rotate FutureWeave "
                        "Encryption Password"
                    ),
                    classes=(
                        "settings-title"
                    ),
                )

                yield Static(
                    (
                        "A safety backup is created "
                        "before rotation.\n"
                        "Existing encrypted runs and "
                        "artifacts are transactionally "
                        "re-encrypted."
                    )
                )

                yield Input(
                    password=True,
                    placeholder=(
                        "Current FutureWeave "
                        "password"
                    ),
                    id=(
                        "settings-old-password"
                    ),
                    classes=(
                        "settings-input"
                    ),
                )

                yield Input(
                    password=True,
                    placeholder=(
                        "New FutureWeave password"
                    ),
                    id=(
                        "settings-new-password"
                    ),
                    classes=(
                        "settings-input"
                    ),
                )

                yield Input(
                    password=True,
                    placeholder=(
                        "Confirm new password"
                    ),
                    id=(
                        "settings-confirm-password"
                    ),
                    classes=(
                        "settings-input"
                    ),
                )

                yield Static(
                    "",
                    id="settings-status",
                )

            with Horizontal(
                id="settings-buttons"
            ):
                yield Button(
                    "APPLY",
                    id="settings-apply",
                    variant="success",
                )

                yield Button(
                    "Close",
                    id="settings-close",
                )

    def submit(
        self,
    ) -> None:
        api_key = (
            self.query_one(
                "#settings-api-key",
                Input,
            )
            .value
            .strip()
        )

        old_password = (
            self.query_one(
                "#settings-old-password",
                Input,
            ).value
        )

        new_password = (
            self.query_one(
                "#settings-new-password",
                Input,
            ).value
        )

        confirmation = (
            self.query_one(
                "#settings-confirm-password",
                Input,
            ).value
        )

        if (
            api_key
            and not looks_like_api_key(
                api_key
            )
        ):
            self.query_one(
                "#settings-status",
                Static,
            ).update(
                (
                    "Replacement API key "
                    "looks invalid."
                )
            )

            return

        rotate = bool(
            old_password
            or new_password
            or confirmation
        )

        if rotate:
            if not old_password:
                self.query_one(
                    "#settings-status",
                    Static,
                ).update(
                    (
                        "Enter the current "
                        "FutureWeave password."
                    )
                )

                return

            if len(
                new_password
            ) < 12:
                self.query_one(
                    "#settings-status",
                    Static,
                ).update(
                    (
                        "New password must "
                        "contain at least "
                        "12 characters."
                    )
                )

                return

            if (
                new_password
                != confirmation
            ):
                self.query_one(
                    "#settings-status",
                    Static,
                ).update(
                    (
                        "Password confirmation "
                        "does not match."
                    )
                )

                return

            if (
                old_password
                == new_password
            ):
                self.query_one(
                    "#settings-status",
                    Static,
                ).update(
                    (
                        "New password must differ "
                        "from the old password."
                    )
                )

                return

        self.dismiss(
            SettingsResult(
                openai_api_key=(
                    api_key
                    or None
                ),

                rotate_password=(
                    rotate
                ),

                old_password=(
                    old_password
                ),

                new_password=(
                    new_password
                ),
            )
        )

    @on(
        Button.Pressed,
        "#settings-apply",
    )
    def apply_pressed(
        self,
    ) -> None:
        self.submit()

    @on(
        Button.Pressed,
        "#settings-close",
    )
    def close_pressed(
        self,
    ) -> None:
        self.dismiss(
            None
        )


# =============================================================================
# HISTORY VAULT
#
# CRITICAL REPAIR:
#
# DO NOT DEFINE:
#
#     def refresh(...)
#
# OR:
#
#     async def refresh(...)
#
# ModalScreen inherits Screen.refresh(*regions, ...).
#
# The old code overrode Textual's renderer method and caused:
#
#     TypeError:
#     HistoryVault.refresh() takes 1 positional argument but 10 were given
#
# Our DB refresh method is called refresh_history_data().
# =============================================================================

class HistoryVault(
    ModalScreen[
        Optional[
            str
        ]
    ]
):
    CSS = """
    HistoryVault {
        align: center middle;
    }

    #history-box {
        width: 96%;
        height: 94%;
        border: heavy $primary;
        background: $surface;
        padding: 1;
    }

    #history-top {
        height: 3;
    }

    #history-search {
        width: 1fr;
    }

    #history-refresh,
    #history-close {
        width: 14;
        margin-left: 1;
    }

    #history-main {
        height: 1fr;
        margin-top: 1;
    }

    #history-left {
        width: 38%;
        padding-right: 1;
        border-right: solid $secondary;
    }

    #history-right {
        width: 62%;
        padding-left: 1;
    }

    #history-runs,
    #history-artifacts {
        height: 3;
    }

    #history-info {
        height: 10;
        margin-top: 1;
        border: solid $secondary;
        padding: 1;
    }

    #history-preview-scroll {
        height: 1fr;
        border: solid $secondary;
        margin-top: 1;
    }

    #history-use {
        height: 3;
        margin-top: 1;
    }
    """

    BINDINGS = [
        Binding(
            "escape",
            "close_history",
            "Close",
        ),
    ]

    def __init__(
        self,
        db: Database,
    ):
        super().__init__()

        self.db = db

        self.runs: List[
            Dict[str, Any]
        ] = []

        self.filtered: List[
            Dict[str, Any]
        ] = []

        self.current_run: Optional[
            Dict[str, Any]
        ] = None

        self.current_artifacts: List[
            Dict[str, Any]
        ] = []

        self.mutating_select = False

        self.history_generation = 0

        self.history_load_task: Optional[
            asyncio.Task
        ] = None

    def compose(
        self,
    ) -> ComposeResult:
        with Vertical(
            id="history-box"
        ):
            yield Label(
                "FutureWeave Ω — History"
            )

            with Horizontal(
                id="history-top"
            ):
                yield Input(
                    placeholder=(
                        "Search prompts, run IDs, "
                        "models..."
                    ),
                    id="history-search",
                )

                yield Button(
                    "Refresh",
                    id="history-refresh",
                )

                yield Button(
                    "Close",
                    id="history-close",
                )

            with Horizontal(
                id="history-main"
            ):
                with Vertical(
                    id="history-left"
                ):
                    yield Select(
                        [],
                        prompt=(
                            "Select historical run"
                        ),
                        id="history-runs",
                    )

                    yield Static(
                        "",
                        id="history-info",
                    )

                with Vertical(
                    id="history-right"
                ):
                    yield Select(
                        [
                            (
                                "Original Prompt",
                                "__objective__",
                            ),
                            (
                                "Final Output",
                                "__final__",
                            ),
                        ],
                        value=(
                            "__objective__"
                        ),
                        id="history-artifacts",
                    )

                    with VerticalScroll(
                        id=(
                            "history-preview-scroll"
                        )
                    ):
                        yield Markdown(
                            "Select a run.",
                            id=(
                                "history-preview"
                            ),
                        )

                    yield Button(
                        "USE ORIGINAL PROMPT",
                        id="history-use",
                        variant="success",
                    )

    # =========================================================================
    # MOUNT
    # =========================================================================

    async def on_mount(
        self,
    ) -> None:
        await self.refresh_history_data()

    # =========================================================================
    # HISTORY REFRESH
    # =========================================================================

    async def refresh_history_data(
        self,
    ) -> None:
        """
        IMPORTANT:

        This intentionally is NOT named refresh().
        """

        self.history_generation += 1

        generation = (
            self.history_generation
        )

        try:
            runs = (
                await self.db.history_runs(
                    1000
                )
            )

        except Exception:
            self.query_one(
                "#history-preview",
                Markdown,
            ).update(
                (
                    "# History Error\n\n"
                    "```text\n"
                    + traceback.format_exc()
                    + "\n```"
                )
            )

            return

        if (
            generation
            != self.history_generation
        ):
            return

        self.runs = runs

        self.apply_filter(
            self.query_one(
                "#history-search",
                Input,
            ).value
        )

    # =========================================================================
    # FILTER
    # =========================================================================

    def apply_filter(
        self,
        search: str,
    ) -> None:
        search = (
            search
            .strip()
            .lower()
        )

        if not search:
            self.filtered = list(
                self.runs
            )

        else:
            self.filtered = []

            for run in self.runs:
                haystack = " ".join(
                    [
                        str(
                            run.get(
                                "run_id",
                                "",
                            )
                        ),
                        str(
                            run.get(
                                "created_at",
                                "",
                            )
                        ),
                        str(
                            run.get(
                                "status",
                                "",
                            )
                        ),
                        str(
                            run.get(
                                "model",
                                "",
                            )
                        ),
                        str(
                            run.get(
                                "objective_plaintext",
                                "",
                            )
                        ),
                    ]
                ).lower()

                if search in haystack:
                    self.filtered.append(
                        run
                    )

        options = []

        for run in self.filtered:
            run_id = str(
                run.get(
                    "run_id",
                    "",
                )
            ).strip()

            if not run_id:
                continue

            objective = re.sub(
                r"\s+",
                " ",
                str(
                    run.get(
                        "objective_plaintext",
                        "",
                    )
                ),
            ).strip()

            if len(
                objective
            ) > 60:
                objective = (
                    objective[:59]
                    + "…"
                )

            options.append(
                (
                    (
                        f"{run.get('created_at', '')} | "
                        f"{run.get('status', '')} | "
                        f"{objective}"
                    ),
                    run_id,
                )
            )

        selector = self.query_one(
            "#history-runs",
            Select,
        )

        self.mutating_select = True

        try:
            selector.set_options(
                options
            )

            if options:
                selector.value = (
                    options[0][1]
                )

            else:
                self.current_run = None

                self.current_artifacts = []

                self.query_one(
                    "#history-info",
                    Static,
                ).update(
                    (
                        "No matching "
                        "historical runs."
                    )
                )

                self.query_one(
                    "#history-preview",
                    Markdown,
                ).update(
                    (
                        "# History\n\n"
                        "No matching historical runs."
                    )
                )

        finally:
            self.mutating_select = False

        if options:
            self.schedule_history_load(
                str(
                    options[0][1]
                )
            )

    # =========================================================================
    # LOAD SCHEDULING
    # =========================================================================

    def schedule_history_load(
        self,
        run_id: str,
    ) -> None:
        run_id = str(
            run_id
        ).strip()

        if is_select_sentinel(
            run_id
        ):
            return

        if (
            self.history_load_task
            and not self.history_load_task
            .done()
        ):
            self.history_load_task.cancel()

        self.history_load_task = (
            asyncio.create_task(
                self.load_run(
                    run_id
                )
            )
        )

    # =========================================================================
    # LOAD
    # =========================================================================

    async def load_run(
        self,
        run_id: str,
    ) -> None:
        run_id = str(
            run_id
        ).strip()

        if is_select_sentinel(
            run_id
        ):
            return

        valid_ids = {
            str(
                run.get(
                    "run_id",
                    "",
                )
            )
            for run
            in self.filtered
            if run.get(
                "run_id"
            )
        }

        if run_id not in valid_ids:
            return

        try:
            bundle = (
                await self.db.history_bundle(
                    run_id
                )
            )

        except asyncio.CancelledError:
            raise

        except Exception:
            self.query_one(
                "#history-preview",
                Markdown,
            ).update(
                (
                    "# History Error\n\n"
                    "```text\n"
                    + traceback.format_exc()
                    + "\n```"
                )
            )

            return

        if bundle is None:
            return

        # Prevent an old async query from overwriting a newer selection.
        selected = (
            self.query_one(
                "#history-runs",
                Select,
            ).value
        )

        if (
            not is_select_sentinel(
                selected
            )
            and str(
                selected
            ).strip()
            != run_id
        ):
            return

        self.current_run = (
            bundle[
                "run"
            ]
        )

        self.current_artifacts = (
            bundle[
                "artifacts"
            ]
        )

        run = self.current_run

        self.query_one(
            "#history-info",
            Static,
        ).update(
            (
                f"Run: "
                f"{run.get('run_id', '')}\n"

                f"Created: "
                f"{run.get('created_at', '')}\n"

                f"Status: "
                f"{run.get('status', '')}\n"

                f"Model: "
                f"{run.get('model', '')}\n"

                f"Loops: "
                f"{run.get('effective_loops', 1)}\n"

                f"Artifacts: "
                f"{len(self.current_artifacts)}"
            )
        )

        options = [
            (
                "Original Prompt",
                "__objective__",
            ),
            (
                "Final Output",
                "__final__",
            ),
        ]

        for artifact in (
            self.current_artifacts
        ):
            artifact_id = str(
                artifact.get(
                    "artifact_id",
                    "",
                )
            ).strip()

            if not artifact_id:
                continue

            options.append(
                (
                    (
                        f"L"
                        f"{safe_int(artifact.get('effective_loop_index', 0)) + 1} "
                        f"{artifact.get('stage', '')} "
                        f"{artifact.get('artifact_type', '')}"
                    ),
                    artifact_id,
                )
            )

        selector = self.query_one(
            "#history-artifacts",
            Select,
        )

        self.mutating_select = True

        try:
            selector.set_options(
                options
            )

            selector.value = (
                "__objective__"
            )

        finally:
            self.mutating_select = False

        self.show_objective()

    # =========================================================================
    # PREVIEW
    # =========================================================================

    def show_objective(
        self,
    ) -> None:
        if not self.current_run:
            return

        value = str(
            self.current_run.get(
                "objective_plaintext",
                "",
            )
        )

        self.query_one(
            "#history-preview",
            Markdown,
        ).update(
            (
                "# Original User Prompt\n\n"
                "```text\n"
                + value
                + "\n```"
            )
        )

    def show_final(
        self,
    ) -> None:
        if not self.current_run:
            return

        value = str(
            self.current_run.get(
                "final_output_plaintext",
                "",
            )
        )

        self.query_one(
            "#history-preview",
            Markdown,
        ).update(
            (
                "# Final Output\n\n"
                + (
                    value
                    or (
                        "*No final output "
                        "stored.*"
                    )
                )
            )
        )

    def show_artifact(
        self,
        artifact_id: str,
    ) -> None:
        artifact_id = str(
            artifact_id
        ).strip()

        if is_select_sentinel(
            artifact_id
        ):
            return

        valid_ids = {
            str(
                artifact.get(
                    "artifact_id",
                    "",
                )
            )
            for artifact
            in self.current_artifacts
            if artifact.get(
                "artifact_id"
            )
        }

        if (
            artifact_id
            not in valid_ids
        ):
            return

        for artifact in (
            self.current_artifacts
        ):
            if str(
                artifact.get(
                    "artifact_id",
                    "",
                )
            ) != artifact_id:
                continue

            self.query_one(
                "#history-preview",
                Markdown,
            ).update(
                (
                    f"# "
                    f"{artifact.get('stage', '')} / "
                    f"{artifact.get('artifact_type', '')}\n\n"
                    + str(
                        artifact.get(
                            "plaintext",
                            "",
                        )
                    )
                )
            )

            return

    # =========================================================================
    # EVENTS
    # =========================================================================

    @on(
        Input.Changed,
        "#history-search",
    )
    def search_changed(
        self,
        event: Input.Changed,
    ) -> None:
        self.apply_filter(
            event.value
        )

    @on(
        Select.Changed,
        "#history-runs",
    )
    def run_changed(
        self,
        event: Select.Changed,
    ) -> None:
        if self.mutating_select:
            return

        if is_select_sentinel(
            event.value
        ):
            return

        run_id = str(
            event.value
        ).strip()

        valid_ids = {
            str(
                run.get(
                    "run_id",
                    "",
                )
            )
            for run
            in self.filtered
            if run.get(
                "run_id"
            )
        }

        if run_id not in valid_ids:
            return

        self.schedule_history_load(
            run_id
        )

    @on(
        Select.Changed,
        "#history-artifacts",
    )
    def artifact_changed(
        self,
        event: Select.Changed,
    ) -> None:
        if self.mutating_select:
            return

        if is_select_sentinel(
            event.value
        ):
            return

        value = str(
            event.value
        ).strip()

        if value == "__objective__":
            self.show_objective()

            return

        if value == "__final__":
            self.show_final()

            return

        self.show_artifact(
            value
        )

    @on(
        Button.Pressed,
        "#history-use",
    )
    def use_prompt_pressed(
        self,
    ) -> None:
        if not self.current_run:
            return

        value = str(
            self.current_run.get(
                "objective_plaintext",
                "",
            )
        )

        if not value:
            return

        if value.startswith(
            "[Unable to decrypt"
        ):
            return

        self.dismiss(
            value
        )

    @on(
        Button.Pressed,
        "#history-refresh",
    )
    async def history_refresh_pressed(
        self,
    ) -> None:
        # DO NOT call self.refresh().
        #
        # Textual owns Screen.refresh().
        await self.refresh_history_data()

    @on(
        Button.Pressed,
        "#history-close",
    )
    def history_close_pressed(
        self,
    ) -> None:
        self.dismiss(
            None
        )

    def action_close_history(
        self,
    ) -> None:
        self.dismiss(
            None
        )

    async def on_unmount(
        self,
    ) -> None:
        if (
            self.history_load_task
            and not self.history_load_task
            .done()
        ):
            self.history_load_task.cancel()

            await asyncio.gather(
                self.history_load_task,
                return_exceptions=True,
            )


# =============================================================================
# MAIN APP
# =============================================================================

class FutureWeaveApp(
    App
):
    """
    IMPORTANT:

    Never define:

        def log(...)

    Textual owns App.log.

    FutureWeave's custom event logger is event_log().
    """

    TITLE = APP_NAME

    SUB_TITLE = APP_VERSION

    CSS = """
    Screen {
        background: $background;
    }

    #main {
        height: 1fr;
    }

    #left {
        width: 40%;
        min-width: 50;
        padding: 1;
        border-right: solid $primary;
    }

    #right {
        width: 60%;
        padding: 1;
    }

    .heading {
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }

    .row {
        height: 3;
    }

    .label {
        width: 19;
    }

    .input {
        width: 1fr;
    }

    #objective {
        height: 17;
        border: solid $secondary;
    }

    #prompt-actions,
    #run-actions {
        height: 3;
        margin-top: 1;
    }

    #paste-button,
    #history-button,
    #settings-button,
    #clear-button,
    #run-button,
    #cancel-button {
        width: 1fr;
        margin-right: 1;
    }

    #progress {
        margin-top: 1;
    }

    #status {
        min-height: 9;
        height: auto;
        border: solid $secondary;
        padding: 1;
        margin-top: 1;
    }

    TabbedContent {
        height: 1fr;
    }

    #output {
        padding: 1;
    }

    #events {
        height: 1fr;
    }

    #telemetry {
        padding: 1;
    }
    """

    BINDINGS = [
        Binding(
            "ctrl+r",
            "run_simulation",
            "Run",
        ),

        Binding(
            "ctrl+h",
            "history",
            "History",
        ),

        Binding(
            "ctrl+s",
            "settings",
            "Settings",
        ),

        Binding(
            "ctrl+x",
            "cancel_simulation",
            "Cancel",
        ),

        Binding(
            "ctrl+q",
            "quit",
            "Quit",
        ),
    ]

    def __init__(
        self,
    ):
        super().__init__()

        self.db = Database(
            DATABASE_PATH
        )

        self.metrics = (
            RuntimeMetrics()
        )

        self.futureweave_key: Optional[
            str
        ] = None

        self.openai_api_key: Optional[
            str
        ] = None

        self.database_ready = False

        self.engine: Optional[
            FutureEngine
        ] = None

        self.engine_task: Optional[
            asyncio.Task
        ] = None

        self.telemetry_task: Optional[
            asyncio.Task
        ] = None

    # =========================================================================
    # COMPOSE
    # =========================================================================

    def compose(
        self,
    ) -> ComposeResult:
        yield Header()

        with Horizontal(
            id="main"
        ):
            with VerticalScroll(
                id="left"
            ):
                yield Label(
                    "Simulation Objective",
                    classes="heading",
                )

                yield PasteFriendlyTextArea(
                    "",
                    id="objective",
                )

                with Horizontal(
                    id="prompt-actions"
                ):
                    yield Button(
                        "Paste",
                        id="paste-button",
                        variant="primary",
                    )

                    yield Button(
                        "History",
                        id="history-button",
                    )

                    yield Button(
                        "Settings",
                        id="settings-button",
                    )

                    yield Button(
                        "Clear",
                        id="clear-button",
                    )

                yield Label(
                    "Engine",
                    classes="heading",
                )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Loops",
                        classes="label",
                    )

                    yield Input(
                        value="3",
                        id="loops",
                        type="integer",
                        classes="input",
                    )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Prompt Depth",
                        classes="label",
                    )

                    yield Input(
                        value="2",
                        id="depth",
                        type="integer",
                        classes="input",
                    )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Candidates",
                        classes="label",
                    )

                    yield Input(
                        value="2",
                        id="candidates",
                        type="integer",
                        classes="input",
                    )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Output Tokens",
                        classes="label",
                    )

                    yield Input(
                        value=str(
                            DEFAULT_OUTPUT_TOKENS
                        ),
                        id="output-tokens",
                        type="integer",
                        classes="input",
                    )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Model",
                        classes="label",
                    )

                    yield Input(
                        value=(
                            DEFAULT_MODEL
                        ),
                        id="model",
                        classes="input",
                    )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Mode",
                        classes="label",
                    )

                    yield Select(
                        [
                            (
                                mode
                                .value
                                .title(),
                                mode.value,
                            )
                            for mode
                            in SimulationMode
                        ],
                        value=(
                            SimulationMode
                            .GENERAL
                            .value
                        ),
                        id="mode",
                        classes="input",
                    )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Encryption",
                        classes="label",
                    )

                    yield Switch(
                        value=True,
                        id="encryption",
                    )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Counterfactuals",
                        classes="label",
                    )

                    yield Switch(
                        value=True,
                        id="counterfactuals",
                    )

                with Horizontal(
                    classes="row"
                ):
                    yield Label(
                        "Red Team",
                        classes="label",
                    )

                    yield Switch(
                        value=True,
                        id="adversarial",
                    )

                with Horizontal(
                    id="run-actions"
                ):
                    yield Button(
                        "RUN Ω",
                        id="run-button",
                        variant="success",
                    )

                    yield Button(
                        "CANCEL",
                        id="cancel-button",
                        variant="error",
                        disabled=True,
                    )

                yield ProgressBar(
                    total=100,
                    show_eta=False,
                    id="progress",
                )

                yield Static(
                    "Initializing...",
                    id="status",
                )

            with Vertical(
                id="right"
            ):
                with TabbedContent():
                    with TabPane(
                        "Output"
                    ):
                        with VerticalScroll():
                            yield Markdown(
                                "# FutureWeave Ω",
                                id="output",
                            )

                    with TabPane(
                        "Events"
                    ):
                        yield Log(
                            id="events",
                            auto_scroll=True,
                        )

                    with TabPane(
                        "Telemetry"
                    ):
                        yield Static(
                            "Initializing...",
                            id="telemetry",
                        )

        yield Footer()

    # =========================================================================
    # HELPERS
    # =========================================================================

    def event_log(
        self,
        text: str,
    ) -> None:
        """
        IMPORTANT:

        This is deliberately NOT named log().
        """

        try:
            self.query_one(
                "#events",
                Log,
            ).write_line(
                (
                    f"{utc_iso()} "
                    f"{text}"
                )
            )

        except Exception:
            pass

    def set_status(
        self,
        text: str,
    ) -> None:
        self.query_one(
            "#status",
            Static,
        ).update(
            text
        )

    def prompt_widget(
        self,
    ) -> PasteFriendlyTextArea:
        return self.query_one(
            "#objective",
            PasteFriendlyTextArea,
        )

    # =========================================================================
    # STARTUP
    # =========================================================================

    async def on_mount(
        self,
    ) -> None:
        self.set_status(
            (
                "Starting "
                "FutureWeave Ω..."
            )
        )

        futureweave = (
            os.getenv(
                "FUTUREWEAVE_KEY",
                "",
            )
        )

        openai_key = (
            os.getenv(
                "OPENAI_API_KEY",
                "",
            )
        )

        if futureweave:
            self.futureweave_key = (
                futureweave
            )

        if openai_key:
            self.openai_api_key = (
                openai_key
            )

        need_futureweave = (
            not bool(
                self.futureweave_key
            )
        )

        need_openai = (
            not bool(
                self.openai_api_key
            )
        )

        if (
            need_futureweave
            or need_openai
        ):
            self.push_screen(
                CredentialSetupModal(
                    need_futureweave=(
                        need_futureweave
                    ),

                    need_openai=(
                        need_openai
                    ),
                ),
                self.receive_startup_credentials,
            )

            return

        await self.finish_startup()

    def receive_startup_credentials(
        self,
        result: Optional[
            StartupCredentials
        ],
    ) -> None:
        if result is None:
            self.exit()

            return

        if result.futureweave_key:
            self.futureweave_key = (
                result.futureweave_key
            )

        if result.openai_api_key:
            self.openai_api_key = (
                result.openai_api_key
            )

        asyncio.create_task(
            self.finish_startup()
        )

    async def finish_startup(
        self,
    ) -> None:
        try:
            if not self.futureweave_key:
                raise RuntimeError(
                    (
                        "FutureWeave password "
                        "is missing."
                    )
                )

            if not self.openai_api_key:
                raise RuntimeError(
                    (
                        "OpenAI API key "
                        "is missing."
                    )
                )

            self.set_status(
                (
                    "Opening database...\n"
                    "Creating safety backup...\n"
                    "Checking migrations..."
                )
            )

            await self.db.open()

            await self.db.initialize_crypto(
                self.futureweave_key
            )

            (
                tested,
                valid,
            ) = (
                await self.db.verify_crypto()
            )

            if not valid:
                await self.db.close()

                self.futureweave_key = None

                self.set_status(
                    (
                        "Incorrect FutureWeave "
                        "database password."
                    )
                )

                self.push_screen(
                    CredentialSetupModal(
                        need_futureweave=True,
                        need_openai=False,
                    ),
                    self.receive_startup_credentials,
                )

                return

            self.database_ready = True

            if (
                self.telemetry_task
                is None
                or self.telemetry_task
                .done()
            ):
                self.telemetry_task = (
                    asyncio.create_task(
                        self.telemetry_loop()
                    )
                )

            verification = (
                (
                    "Historical AES-GCM "
                    "password verified."
                )
                if tested
                else (
                    "No encrypted historical "
                    "record available for "
                    "password verification."
                )
            )

            self.set_status(
                (
                    "Ready.\n"
                    f"{verification}\n"
                    "OpenAI API key: "
                    "configured in memory.\n"
                    f"Database: {DATABASE_PATH}\n"
                    "Ctrl+H History | "
                    "Ctrl+S Settings"
                )
            )

            self.prompt_widget().focus()

        except Exception:
            self.database_ready = False

            with contextlib.suppress(
                Exception
            ):
                await self.db.close()

            self.push_screen(
                ErrorModal(
                    traceback.format_exc()
                )
            )

    # =========================================================================
    # SETTINGS
    # =========================================================================

    async def action_settings(
        self,
    ) -> None:
        if not self.database_ready:
            self.set_status(
                (
                    "Database is not "
                    "unlocked yet."
                )
            )

            return

        self.push_screen(
            SettingsModal(
                api_key_present=bool(
                    self.openai_api_key
                ),

                database_path=(
                    DATABASE_PATH
                ),
            ),
            self.receive_settings,
        )

    @on(
        Button.Pressed,
        "#settings-button",
    )
    async def settings_button_pressed(
        self,
    ) -> None:
        await self.action_settings()

    def receive_settings(
        self,
        result: Optional[
            SettingsResult
        ],
    ) -> None:
        if result is None:
            return

        asyncio.create_task(
            self.apply_settings(
                result
            )
        )

    async def apply_settings(
        self,
        result: SettingsResult,
    ) -> None:
        try:
            messages = []

            if result.openai_api_key:
                self.openai_api_key = (
                    result.openai_api_key
                )

                # Process-local only.
                #
                # This does not modify .bashrc,
                # .profile, or any disk config.
                os.environ[
                    "OPENAI_API_KEY"
                ] = (
                    result.openai_api_key
                )

                messages.append(
                    (
                        "OpenAI API key "
                        "updated for this process."
                    )
                )

            if result.rotate_password:
                if (
                    self.engine_task
                    and not self.engine_task
                    .done()
                ):
                    raise RuntimeError(
                        (
                            "Cancel the active "
                            "simulation before "
                            "rotating encryption."
                        )
                    )

                self.set_status(
                    (
                        "Rotating encryption "
                        "password...\n"
                        "Creating backup first..."
                    )
                )

                backup = (
                    await self.db.rotate_password(
                        old_password=(
                            result.old_password
                        ),

                        new_password=(
                            result.new_password
                        ),
                    )
                )

                self.futureweave_key = (
                    result.new_password
                )

                os.environ[
                    "FUTUREWEAVE_KEY"
                ] = (
                    result.new_password
                )

                messages.append(
                    (
                        "FutureWeave password "
                        "rotated successfully."
                    )
                )

                messages.append(
                    (
                        "Safety backup:\n"
                        f"{backup}"
                    )
                )

            self.set_status(
                (
                    "\n".join(
                        messages
                    )
                    if messages
                    else (
                        "No settings changed."
                    )
                )
            )

        except Exception:
            self.push_screen(
                ErrorModal(
                    traceback.format_exc()
                )
            )

    # =========================================================================
    # HISTORY
    # =========================================================================

    async def action_history(
        self,
    ) -> None:
        if not self.database_ready:
            self.set_status(
                (
                    "Database is not "
                    "unlocked yet."
                )
            )

            return

        self.push_screen(
            HistoryVault(
                self.db
            ),
            self.receive_history_prompt,
        )

    @on(
        Button.Pressed,
        "#history-button",
    )
    async def history_button_pressed(
        self,
    ) -> None:
        await self.action_history()

    def receive_history_prompt(
        self,
        prompt: Optional[
            str
        ],
    ) -> None:
        if not prompt:
            return

        self.prompt_widget().load_text(
            prompt
        )

        self.prompt_widget().focus()

        self.set_status(
            (
                "Historical prompt restored.\n"
                f"{len(prompt):,} characters."
            )
        )

    # =========================================================================
    # PASTE
    # =========================================================================

    @on(
        Button.Pressed,
        "#paste-button",
    )
    async def paste_button_pressed(
        self,
    ) -> None:
        widget = (
            self.prompt_widget()
        )

        widget.focus()

        await widget.action_system_paste()

    @on(
        PasteFriendlyTextArea.PasteResult
    )
    def paste_result(
        self,
        event: PasteFriendlyTextArea.PasteResult,
    ) -> None:
        self.set_status(
            event.message
        )

    # =========================================================================
    # CLEAR
    # =========================================================================

    @on(
        Button.Pressed,
        "#clear-button",
    )
    def clear_button_pressed(
        self,
    ) -> None:
        self.prompt_widget().load_text(
            ""
        )

        self.prompt_widget().focus()

    # =========================================================================
    # RUN
    # =========================================================================

    @on(
        Button.Pressed,
        "#run-button",
    )
    async def run_button_pressed(
        self,
    ) -> None:
        await self.action_run_simulation()

    async def action_run_simulation(
        self,
    ) -> None:
        try:
            if not self.database_ready:
                raise RuntimeError(
                    (
                        "Database is not "
                        "unlocked."
                    )
                )

            if not self.openai_api_key:
                self.push_screen(
                    CredentialSetupModal(
                        need_futureweave=False,
                        need_openai=True,
                    ),
                    self.receive_missing_api_key,
                )

                return

            if (
                self.engine_task
                and not self.engine_task
                .done()
            ):
                return

            objective = (
                self.prompt_widget()
                .text
                .strip()
            )

            if not objective:
                raise ValueError(
                    "Objective is empty."
                )

            loops = int(
                clamp(
                    safe_int(
                        self.query_one(
                            "#loops",
                            Input,
                        ).value,
                        3,
                    ),
                    MIN_LOOPS,
                    MAX_LOOPS,
                )
            )

            depth = int(
                clamp(
                    safe_int(
                        self.query_one(
                            "#depth",
                            Input,
                        ).value,
                        2,
                    ),
                    1,
                    5,
                )
            )

            candidates = int(
                clamp(
                    safe_int(
                        self.query_one(
                            "#candidates",
                            Input,
                        ).value,
                        2,
                    ),
                    1,
                    4,
                )
            )

            output_tokens = int(
                clamp(
                    safe_int(
                        self.query_one(
                            "#output-tokens",
                            Input,
                        ).value,
                        DEFAULT_OUTPUT_TOKENS,
                    ),
                    1000,
                    30000,
                )
            )

            model = (
                self.query_one(
                    "#model",
                    Input,
                )
                .value
                .strip()
                or DEFAULT_MODEL
            )

            mode_value = (
                self.query_one(
                    "#mode",
                    Select,
                ).value
            )

            if is_select_sentinel(
                mode_value
            ):
                mode = (
                    SimulationMode.GENERAL
                )

            else:
                mode = (
                    SimulationMode(
                        str(
                            mode_value
                        )
                    )
                )

            config = EngineConfig(
                loops=(
                    loops
                ),

                prompt_depth=(
                    depth
                ),

                mode=(
                    mode
                ),

                encryption=(
                    self.query_one(
                        "#encryption",
                        Switch,
                    ).value
                ),

                counterfactuals=(
                    self.query_one(
                        "#counterfactuals",
                        Switch,
                    ).value
                ),

                adversarial=(
                    self.query_one(
                        "#adversarial",
                        Switch,
                    ).value
                ),

                model=ModelConfig(
                    model=(
                        model
                    ),

                    max_output_tokens=(
                        output_tokens
                    ),

                    candidates=(
                        candidates
                    ),

                    concurrency=(
                        min(
                            4,
                            max(
                                1,
                                candidates,
                            ),
                        )
                    ),
                ),
            )

            gateway = ModelGateway(
                api_key=(
                    self.openai_api_key
                ),

                config=(
                    config.model
                ),

                metrics=(
                    self.metrics
                ),
            )

            async def event_callback(
                message: str,
                progress: float,
                content: Optional[
                    str
                ],
            ) -> None:
                self.set_status(
                    message
                )

                self.event_log(
                    message
                )

                self.query_one(
                    "#progress",
                    ProgressBar,
                ).update(
                    progress=int(
                        clamp(
                            progress,
                            0.0,
                            1.0,
                        )
                        * 100
                    )
                )

                if content:
                    self.query_one(
                        "#output",
                        Markdown,
                    ).update(
                        content
                    )

            self.engine = FutureEngine(
                db=(
                    self.db
                ),

                gateway=(
                    gateway
                ),

                config=(
                    config
                ),

                event_callback=(
                    event_callback
                ),
            )

            self.query_one(
                "#run-button",
                Button,
            ).disabled = True

            self.query_one(
                "#cancel-button",
                Button,
            ).disabled = False

            self.query_one(
                "#progress",
                ProgressBar,
            ).update(
                progress=0
            )

            self.engine_task = (
                asyncio.create_task(
                    self.execute_engine(
                        objective
                    )
                )
            )

        except Exception:
            self.push_screen(
                ErrorModal(
                    traceback.format_exc()
                )
            )

    def receive_missing_api_key(
        self,
        result: Optional[
            StartupCredentials
        ],
    ) -> None:
        if result is None:
            return

        if result.openai_api_key:
            self.openai_api_key = (
                result.openai_api_key
            )

            os.environ[
                "OPENAI_API_KEY"
            ] = (
                result.openai_api_key
            )

            self.set_status(
                (
                    "OpenAI API key configured "
                    "for this process.\n"
                    "Press RUN Ω again."
                )
            )

    async def execute_engine(
        self,
        objective: str,
    ) -> None:
        try:
            if self.engine is None:
                raise RuntimeError(
                    (
                        "Engine is not "
                        "initialized."
                    )
                )

            (
                run_id,
                final,
            ) = (
                await self.engine.run(
                    objective
                )
            )

            self.query_one(
                "#output",
                Markdown,
            ).update(
                final
            )

            self.query_one(
                "#progress",
                ProgressBar,
            ).update(
                progress=100
            )

            self.set_status(
                (
                    "Completed.\n"
                    f"Run: {run_id}\n"
                    "Ctrl+H History\n"
                    "Ctrl+S Settings"
                )
            )

        except asyncio.CancelledError:
            self.set_status(
                "Simulation cancelled."
            )

        except Exception:
            self.push_screen(
                ErrorModal(
                    traceback.format_exc()
                )
            )

        finally:
            self.query_one(
                "#run-button",
                Button,
            ).disabled = False

            self.query_one(
                "#cancel-button",
                Button,
            ).disabled = True

    # =========================================================================
    # CANCEL
    # =========================================================================

    @on(
        Button.Pressed,
        "#cancel-button",
    )
    async def cancel_button_pressed(
        self,
    ) -> None:
        await self.action_cancel_simulation()

    async def action_cancel_simulation(
        self,
    ) -> None:
        if self.engine:
            self.engine.cancel()

        if self.engine_task:
            self.engine_task.cancel()

        self.set_status(
            "Cancellation requested..."
        )

    # =========================================================================
    # TELEMETRY
    # =========================================================================

    async def telemetry_loop(
        self,
    ) -> None:
        process = psutil.Process(
            os.getpid()
        )

        psutil.cpu_percent(
            interval=None
        )

        while True:
            try:
                cpu = (
                    psutil.cpu_percent(
                        interval=None
                    )
                )

                memory = (
                    psutil
                    .virtual_memory()
                    .percent
                )

                rss = (
                    process
                    .memory_info()
                    .rss
                    / 1024
                    / 1024
                )

                latencies = list(
                    self.metrics
                    .latencies
                )

                average_latency = (
                    (
                        sum(
                            latencies
                        )
                        / len(
                            latencies
                        )
                    )
                    if latencies
                    else 0.0
                )

                schema = (
                    await self.db.get_metadata(
                        "schema_version"
                    )
                    if self.database_ready
                    else "locked"
                )

                self.query_one(
                    "#telemetry",
                    Static,
                ).update(
                    (
                        f"FutureWeave Ω "
                        f"{APP_VERSION}\n\n"

                        f"Schema: "
                        f"{schema}\n"

                        f"Database:\n"
                        f"{DATABASE_PATH}\n\n"

                        "Database unlocked: "
                        f"{self.database_ready}\n"

                        "FutureWeave key: "
                        + (
                            "loaded in memory"
                            if self.futureweave_key
                            else "missing"
                        )
                        + "\n"

                        "OpenAI API key: "
                        + (
                            "loaded in memory"
                            if self.openai_api_key
                            else "missing"
                        )
                        + "\n\n"

                        f"API calls: "
                        f"{self.metrics.calls}\n"

                        f"Successful: "
                        f"{self.metrics.successes}\n"

                        f"Retries: "
                        f"{self.metrics.retries}\n"

                        f"Failures: "
                        f"{self.metrics.failures}\n\n"

                        f"Input tokens: "
                        f"{self.metrics.input_tokens:,}\n"

                        f"Output tokens: "
                        f"{self.metrics.output_tokens:,}\n"

                        f"Average latency: "
                        f"{average_latency:.2f}s\n\n"

                        f"CPU: "
                        f"{cpu:.1f}%\n"

                        f"RAM: "
                        f"{memory:.1f}%\n"

                        f"RSS: "
                        f"{rss:.1f} MB\n\n"

                        "SQLite WAL: enabled\n"

                        "AES-256-GCM: enabled\n"

                        "Scrypt KDF: enabled\n"

                        "Transactional password rotation: enabled\n"

                        "Pre-rotation backup: enabled\n"

                        "Select.NULL guard: enabled\n"

                        "History async race guard: enabled\n"

                        "Screen.refresh collision: repaired\n"

                        "App.log collision: repaired"
                    )
                )

                await asyncio.sleep(
                    1.0
                )

            except asyncio.CancelledError:
                raise

            except Exception:
                await asyncio.sleep(
                    1.0
                )

    # =========================================================================
    # SHUTDOWN
    # =========================================================================

    async def on_unmount(
        self,
    ) -> None:
        if self.engine:
            self.engine.cancel()

        if self.engine_task:
            self.engine_task.cancel()

        if self.telemetry_task:
            self.telemetry_task.cancel()

            await asyncio.gather(
                self.telemetry_task,
                return_exceptions=True,
            )

        with contextlib.suppress(
            Exception
        ):
            await self.db.close()

        self.futureweave_key = None

        self.openai_api_key = None


# =============================================================================
# ENTRY
# =============================================================================

def main(
) -> int:
    try:
        FutureWeaveApp().run()

        return 0

    except KeyboardInterrupt:
        return 130

    except Exception:
        traceback.print_exc()

        return 1


if __name__ == "__main__":
    raise SystemExit(
        main()
    )

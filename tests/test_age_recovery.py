import hashlib
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from ops.restore_check import RestoreCheckError, StateExpectation, validate_restore

CURSOR_VALUE = "synthetic-age-recovery-cursor"
EPOCH_VALUE = 41
PUBLIC_KEY = re.compile(rb"(?mi)^(?:#\s*)?public key:\s*(age1[0-9a-z]+)\s*$")


@dataclass(frozen=True)
class SyntheticAgeFixture:
    age: str
    age_keygen: str
    identity: bytes = field(repr=False)
    ciphertext: Path
    private_dir: Path
    plaintext_sha256: str


@pytest.fixture(scope="module")
def age_tools():
    age = shutil.which("age")
    age_keygen = shutil.which("age-keygen")
    missing = [
        name
        for name, path in (("age", age), ("age-keygen", age_keygen))
        if path is None
    ]
    if missing:
        pytest.skip(f"installed age recovery tools unavailable: {', '.join(missing)}")
    return age, age_keygen


def _new_identity(age_keygen: str) -> tuple[bytes, str]:
    generated = subprocess.run(
        [age_keygen],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    identity = generated.stdout
    if generated.returncode != 0 or not identity:
        pytest.fail(
            "age-keygen did not create a synthetic in-memory identity", pytrace=False
        )

    emitted = generated.stderr
    recipient = PUBLIC_KEY.search(emitted)
    if recipient is None:
        pytest.fail("age-keygen did not emit a recipient", pytrace=False)
    return identity, recipient.group(1).decode("ascii")


def _private_directory(tmp_path: Path) -> Path:
    private_dir = tmp_path.resolve() / "private-age-recovery"
    private_dir.mkdir(mode=0o700)
    private_dir.chmod(0o700)
    return private_dir


@pytest.fixture
def encrypted_recovery(tmp_path, age_tools):
    age, age_keygen = age_tools
    private_dir = _private_directory(tmp_path)
    database = private_dir / "synthetic-source.sqlite"
    ciphertext = private_dir / "synthetic-ciphertext.age"

    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute(
            "CREATE TABLE synthetic_records "
            "(record_id INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE recovery_state "
            "(name TEXT PRIMARY KEY, cursor TEXT NOT NULL, epoch INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO synthetic_records VALUES (?, ?)",
            (1, "synthetic-payload"),
        )
        connection.execute(
            "INSERT INTO recovery_state VALUES (?, ?, ?)",
            ("primary", CURSOR_VALUE, EPOCH_VALUE),
        )
        connection.commit()
    finally:
        connection.close()
    database.chmod(0o600)

    identity, recipient = _new_identity(age_keygen)
    plaintext = database.read_bytes()
    encrypted = subprocess.run(
        [age, "-r", recipient, "-o", str(ciphertext)],
        input=plaintext,
        capture_output=True,
        check=False,
    )
    if encrypted.returncode != 0 or not ciphertext.is_file():
        pytest.fail("age did not encrypt the synthetic SQLite fixture", pytrace=False)
    ciphertext.chmod(0o600)

    secret_key = next(
        (line for line in identity.splitlines() if line.startswith(b"AGE-SECRET-KEY-")),
        None,
    )
    if secret_key is None or any(
        secret_key in artifact.read_bytes() for artifact in (database, ciphertext)
    ):
        pytest.fail(
            "synthetic identity was not kept exclusively in memory", pytrace=False
        )
    if {item.name for item in private_dir.iterdir()} != {
        database.name,
        ciphertext.name,
    }:
        pytest.fail(
            "unexpected persistent artifact in private fixture directory", pytrace=False
        )

    return SyntheticAgeFixture(
        age=age,
        age_keygen=age_keygen,
        identity=identity,
        ciphertext=ciphertext,
        private_dir=private_dir,
        plaintext_sha256=hashlib.sha256(plaintext).hexdigest(),
    )


def _validate_synthetic_database(path: Path, expected_sha256: str):
    return validate_restore(
        path,
        expected_sha256=expected_sha256,
        expected_row_counts={"synthetic_records": 1, "recovery_state": 1},
        cursor_expectations=(
            StateExpectation(
                "recovery_state", "name", "primary", "cursor", CURSOR_VALUE
            ),
        ),
        epoch_expectations=(
            StateExpectation("recovery_state", "name", "primary", "epoch", EPOCH_VALUE),
        ),
    )


def _decrypt(age: str, identity: bytes, ciphertext: Path, output: Path):
    return subprocess.run(
        [age, "--decrypt", "-i", "-", "-o", str(output), str(ciphertext)],
        input=identity,
        capture_output=True,
        check=False,
    )


def test_decrypts_and_validates_a_synthetic_standalone_sqlite(encrypted_recovery):
    output = encrypted_recovery.private_dir / "synthetic-restored.sqlite"
    decrypted = _decrypt(
        encrypted_recovery.age,
        encrypted_recovery.identity,
        encrypted_recovery.ciphertext,
        output,
    )
    assert decrypted.returncode == 0, "age failed to decrypt the synthetic fixture"
    output.chmod(0o600)

    report = _validate_synthetic_database(output, encrypted_recovery.plaintext_sha256)

    assert report.sha256 == encrypted_recovery.plaintext_sha256
    assert report.row_counts == (("recovery_state", 1), ("synthetic_records", 1))
    assert report.cursor_checks == 1
    assert report.epoch_checks == 1


def _assert_no_usable_output(output: Path, expected_sha256: str) -> None:
    try:
        _validate_synthetic_database(output, expected_sha256)
    except RestoreCheckError:
        return
    pytest.fail("failed age decryption left a usable SQLite output", pytrace=False)


@pytest.mark.parametrize("failure", ["wrong-key", "tampered", "truncated"])
def test_invalid_ciphertext_or_identity_fails_without_usable_output(
    encrypted_recovery, failure
):
    ciphertext = encrypted_recovery.ciphertext
    identity = encrypted_recovery.identity

    if failure == "wrong-key":
        identity, _ = _new_identity(encrypted_recovery.age_keygen)
    elif failure == "tampered":
        ciphertext = encrypted_recovery.private_dir / "synthetic-tampered.age"
        contents = bytearray(encrypted_recovery.ciphertext.read_bytes())
        contents[-1] ^= 1
        ciphertext.write_bytes(contents)
        ciphertext.chmod(0o600)
    else:
        ciphertext = encrypted_recovery.private_dir / "synthetic-truncated.age"
        contents = encrypted_recovery.ciphertext.read_bytes()
        ciphertext.write_bytes(contents[: max(1, len(contents) // 2)])
        ciphertext.chmod(0o600)

    output = encrypted_recovery.private_dir / f"synthetic-failed-{failure}.sqlite"
    assert not output.exists()
    decrypted = _decrypt(encrypted_recovery.age, identity, ciphertext, output)
    assert decrypted.returncode != 0, f"age accepted the {failure} recovery input"
    _assert_no_usable_output(output, encrypted_recovery.plaintext_sha256)

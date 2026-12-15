import hashlib
import io
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from ops.recovery_stream import EncryptionReceipt, RecoveryStreamError, encrypt_stream

PUBLIC_KEY = re.compile(rb"(?mi)^(?:#\s*)?public key:\s*(age1[0-9a-z]+)\s*$")
SECRET_KEY = re.compile(rb"(?m)^AGE-SECRET-KEY-[A-Z0-9-]+$")
PAYLOAD = b"synthetic sealed stream\x00with binary\xffdata\n"


@dataclass(frozen=True)
class AgeFixture:
    age: str
    age_keygen: str
    identity: bytes = field(repr=False)
    recipient: str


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
        pytest.skip(f"installed age tools unavailable: {', '.join(missing)}")
    return age, age_keygen


def _new_identity(age_keygen: str) -> tuple[bytes, str]:
    generated = subprocess.run(
        [age_keygen],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if generated.returncode != 0 or not generated.stdout:
        pytest.fail(
            "age-keygen did not create an in-memory test identity", pytrace=False
        )
    recipient = PUBLIC_KEY.search(generated.stderr)
    if recipient is None:
        pytest.fail("age-keygen did not emit a recipient", pytrace=False)
    return generated.stdout, recipient.group(1).decode("ascii")


@pytest.fixture
def private_output_dir(tmp_path: Path) -> Path:
    directory = tmp_path.resolve() / "private-age-stream"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory


@pytest.fixture
def age_identity(age_tools) -> AgeFixture:
    age, age_keygen = age_tools
    identity, recipient = _new_identity(age_keygen)
    return AgeFixture(age, age_keygen, identity, recipient)


def test_encrypts_stream_with_private_atomic_output_and_safe_receipt(
    age_identity, private_output_dir
):
    output = private_output_dir / "synthetic-ciphertext.age"
    receipt = encrypt_stream(
        io.BytesIO(PAYLOAD),
        output,
        recipient=age_identity.recipient,
        age_binary=age_identity.age,
    )

    ciphertext = output.read_bytes()
    assert isinstance(receipt, EncryptionReceipt)
    assert receipt.sha256 == hashlib.sha256(ciphertext).hexdigest()
    assert receipt.size == len(ciphertext)
    assert output.stat().st_mode & 0o777 == 0o600
    assert {item.name for item in private_output_dir.iterdir()} == {output.name}
    secret = SECRET_KEY.search(age_identity.identity)
    assert secret is not None
    assert secret.group(0) not in ciphertext

    decrypted = subprocess.run(
        [age_identity.age, "--decrypt", "-i", "-", str(output)],
        input=age_identity.identity,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    assert decrypted.returncode == 0
    assert decrypted.stdout == PAYLOAD
    assert {item.name for item in private_output_dir.iterdir()} == {output.name}


def test_rejects_path_sources_instead_of_opening_unsealed_inputs(
    age_identity, private_output_dir
):
    with pytest.raises(RecoveryStreamError, match="already-open binary stream"):
        encrypt_stream(
            private_output_dir / "not-opened-input",
            private_output_dir / "ciphertext.age",
            recipient=age_identity.recipient,
            age_binary=age_identity.age,
        )
    assert list(private_output_dir.iterdir()) == []


def test_refuses_to_overwrite_existing_output_without_reading_input(
    age_identity, private_output_dir
):
    output = private_output_dir / "existing.age"
    original = b"existing synthetic output"
    output.write_bytes(original)
    output.chmod(0o600)

    class UnreadInput:
        def read(self, _size):
            pytest.fail("input was read after output collision")

    with pytest.raises(RecoveryStreamError, match="already exists"):
        encrypt_stream(
            UnreadInput(),
            output,
            recipient=age_identity.recipient,
            age_binary=age_identity.age,
        )
    assert output.read_bytes() == original
    assert {item.name for item in private_output_dir.iterdir()} == {output.name}


def test_atomic_install_refuses_a_destination_created_during_encryption(
    age_identity, private_output_dir, monkeypatch
):
    from ops import recovery_stream

    output = private_output_dir / "raced.age"
    original = b"concurrent synthetic output"
    real_link = recovery_stream.os.link

    def create_destination_then_link(*args, **kwargs):
        output.write_bytes(original)
        output.chmod(0o600)
        return real_link(*args, **kwargs)

    monkeypatch.setattr(recovery_stream.os, "link", create_destination_then_link)
    with pytest.raises(RecoveryStreamError, match="already exists"):
        encrypt_stream(
            io.BytesIO(PAYLOAD),
            output,
            recipient=age_identity.recipient,
            age_binary=age_identity.age,
        )

    assert output.read_bytes() == original
    assert {item.name for item in private_output_dir.iterdir()} == {output.name}


def test_age_failure_leaves_no_output_or_temporary_ciphertext(
    age_identity, private_output_dir
):
    output = private_output_dir / "failed.age"
    with pytest.raises(RecoveryStreamError, match="age encryption failed"):
        encrypt_stream(
            io.BytesIO(PAYLOAD),
            output,
            recipient="age1invalid",
            age_binary=age_identity.age,
        )
    assert not output.exists()
    assert list(private_output_dir.iterdir()) == []


def test_source_read_failure_leaves_no_output_or_temporary_ciphertext(
    age_identity, private_output_dir
):
    output = private_output_dir / "source-failed.age"

    class FailedInput:
        def read(self, _size):
            raise OSError("synthetic source content must not leak")

    with pytest.raises(RecoveryStreamError) as raised:
        encrypt_stream(
            FailedInput(),
            output,
            recipient=age_identity.recipient,
            age_binary=age_identity.age,
        )
    assert "synthetic source content" not in str(raised.value)
    assert not output.exists()
    assert list(private_output_dir.iterdir()) == []

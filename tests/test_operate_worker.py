import hashlib
import io
import json
import os
import selectors
import subprocess
import sys
import tarfile
import threading
import time
import tracemalloc
from pathlib import Path

import pytest

from devagent.operate import worker
from devagent.operate.records import Rejected
from devagent.operate.worker import (ACTION_SCHEMA, NoFolder, SessionLost, Turn, Worker, WorkerError, action_of,
                                     changed_files, pack, secret_like, unpack)


# A stop that fails in a thread must fail its test, not only print a warning.
pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")

# --- files as a tar -------------------------------------------------------

def entry(name, content=b"", **fields):
    member = tarfile.TarInfo(name)
    member.size = len(content)
    for key, value in fields.items():
        setattr(member, key, value)
    return member, content


def tar(*entries):
    """A tar as a hostile sender could write it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", encoding="utf-8") as archive:
        for member, content in entries:
            archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def test_packed_files_come_back_unchanged():
    files = {"settings.toml": b"port = 8080\r\n", "empty": b"", "docs/\u00fcber uns.md": "\u4f60\u597d".encode(),
             "/".join(["a-long-folder-name"] * 12) + "/b": b"\x00\xff"}
    assert unpack(pack(files)) == files
    assert unpack(pack({})) == {}


def test_unpack_skips_folders_and_a_leading_dot():
    folder = {"type": tarfile.DIRTYPE}
    assert unpack(tar(entry(".", **folder), entry("./web", **folder), entry("./web/a.toml", b"1"))) \
        == {"web/a.toml": b"1"}


@pytest.mark.parametrize("bad", [
    entry("a", type=tarfile.SYMTYPE, linkname="/etc/passwd"),
    entry("a", type=tarfile.LNKTYPE, linkname="settings.toml"),
    entry("a", type=tarfile.CHRTYPE, devmajor=1, devminor=3),
    entry("a", type=tarfile.BLKTYPE),
    entry("a", type=tarfile.FIFOTYPE),
    entry("a", type=tarfile.CONTTYPE),
    entry("a", type=b"Z"),
    entry("a", b"1", pax_headers={"GNU.sparse.map": "0,1", "GNU.sparse.size": "99999999999"}),
    entry("a", b"1", pax_headers={"GNU.sparse.map": "5,1", "GNU.sparse.size": "6"}),
    entry("/etc/passwd", b"1"),
    entry("//etc/passwd", b"1"),
    entry("../a", b"1"),
    entry("web/../../a", b"1"),
    entry("..", type=tarfile.DIRTYPE),
    entry("a\nb", b"1"),
    entry("a\u202eb", b"1"),
    entry("a\u3164", b"1"),
    entry("a\u2800b", b"1"),
    entry("a\u034f", b"1"),
    entry("a\udcffb", b"1"),
    entry(".", b"1"),
    entry("settings.toml", b"2"),
    entry("./settings.toml", b"2"),
    entry("settings.toml/a", b"2"),
], ids=lambda bad: f"{bad[0].type!r}-{bad[0].name!a}")
def test_unpack_rejects(bad):
    with pytest.raises(Rejected) as caught:
        unpack(tar(entry("settings.toml", b"1"), bad))
    assert "\n" not in str(caught.value) and "passwd" not in str(caught.value)


@pytest.mark.parametrize("name", ["bad-\udcff.txt", "a\nb", "a\u202eb", "a\u3164"])
def test_an_unusual_name_is_shown_in_a_safe_form(name):
    with pytest.raises(Rejected) as caught:
        unpack(tar(entry(name, b"1")))
    assert str(caught.value) == (f"The file name {ascii(name)} is not UTF-8 or has characters that nobody can see. "
                                 "Give the file a plain name.")


def test_a_very_deep_folder_is_refused():
    assert unpack(tar(entry("/".join("d" * 49) + "/a", b"1")))
    with pytest.raises(Rejected, match="more than 50 deep"):
        unpack(tar(entry("/".join("d" * 50) + "/a", b"1")))


def test_a_link_is_rejected_and_its_target_never_opened(tmp_path, monkeypatch):
    (tmp_path / "private").write_text("private content")
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "a").symlink_to(tmp_path / "private")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.add(tmp_path / "repo", arcname="")

    def opened(*args, **kwargs):
        raise AssertionError("a file was opened")
    monkeypatch.setattr("builtins.open", opened)
    monkeypatch.setattr("tarfile.bltn_open", opened)
    monkeypatch.setattr("os.open", opened)
    with pytest.raises(Rejected, match="^a is a link"):
        unpack(buffer.getvalue())


def lying(size, kind=tarfile.REGTYPE):
    member = tarfile.TarInfo("a")
    member.size, member.type = size, kind
    return member.tobuf(tarfile.GNU_FORMAT)


GOOD = tar(entry("a", b"1" * 600), entry("b", b"2" * 600))


@pytest.mark.parametrize("data", [
    b"", b"no tar", b"\0" * 100, GOOD[:700], GOOD[:1536], GOOD[:1700], GOOD[:3072], GOOD[:1536] + b"x" * 512 + GOOD[2048:],
    GOOD + b"more", lying(2 ** 40) + b"\0" * 2048, lying(-512) + b"\0" * 2048, lying(-1024) + b"\0" * 2048,
], ids=range(12))
def test_unpack_rejects_a_damaged_tar(data):
    with pytest.raises(Rejected, match="damaged"):
        unpack(data)


@pytest.mark.parametrize("data", [
    tarfile.TarInfo.create_pax_global_header({"a": "b"}) + GOOD,
    tar(entry("a", b"1", pax_headers={"uname": "x" * 10_000})),
    tar(entry("a", b"1", pax_headers={"size": "1"})), tar(entry("a", b"1", pax_headers={"comment": "x"})),
    lying(512, tarfile.GNUTYPE_SPARSE) + b"\0" * 2048, lying(5, tarfile.GNUTYPE_LONGNAME) * 3000,
], ids=["global header", "long extended header", "size", "comment", "old sparse file", "old long names"])
def test_unpack_refuses_what_the_launcher_never_writes(data):
    with pytest.raises(Rejected, match="damaged|special file"):
        unpack(data)


def test_a_tar_with_many_headers_takes_little_memory():
    data = tar(*(entry(f"f{number}", pax_headers={"uname": "x" * 9_000}) for number in range(60)))
    tracemalloc.start()
    try:
        assert len(unpack(data)) == 60
        assert tracemalloc.get_traced_memory()[1] < 3 * len(data)
    finally:
        tracemalloc.stop()


def test_unpack_reads_no_compressed_tar():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        archive.addfile(entry("a")[0])
    with pytest.raises(Rejected):
        unpack(buffer.getvalue())


def test_unpack_rejects_more_than_the_limit(monkeypatch):
    data = pack({"a": b"1" * 20_000})
    monkeypatch.setattr(worker, "LIMIT", len(data))
    assert unpack(data)
    monkeypatch.setattr(worker, "LIMIT", len(data) - 1)
    with pytest.raises(Rejected, match="50 MB"):
        unpack(data)


# --- what looks like a key ------------------------------------------------
# Put together here, so that no scanner takes this file for a leak.

RANDOM = "a1B2c3D4" * 5
GITHUB = "ghp" + "_" + RANDOM
COMMIT = "4c4612c457" * 4
JWT = "eyJ" + ".".join([RANDOM] * 3)
BLOCK = "-----BEGIN " + "RSA PRIVATE KEY-----\n%s\n-----END " + "RSA PRIVATE KEY-----\n"


def wrapped(text, width, indent=""):
    return "\n".join(indent + text[at:at + width] for at in range(0, len(text), width))


@pytest.mark.parametrize("text, kind", [
    (BLOCK % "MIIEow", "a private key"),
    ("-----BEGIN " + "PGP PRIVATE KEY BLOCK-----\nabc", "a private key"),
    ("url = https://x:" + GITHUB + "@example.com", "a GitHub token"),
    ("github" + "_pat_" + RANDOM, "a GitHub token"),
    ("glpat" + "-" + RANDOM, "a GitLab token"),
    ("use sk" + "-proj-" + RANDOM, "an API key"),
    ("xoxb" + "-" + RANDOM, "a Slack token"),
    ("AKIA" + "ABCDEFGH12345678", "an AWS key"),
    ("https://example.com/open-apis/bot/v2/hook/" + "01a2c12e-6174-7350-a6b0-354b3ee25975", "the address of a web hook"),
    ("https://hooks.slack" + ".com/services/T0000000/B0000000/" + RANDOM, "the address of a web hook"),
    ("Bearer eyJ" + f"{RANDOM}.{RANDOM}.{RANDOM}", "a JSON web token"),
    ("API_KEY=" + "abcdefgh12345678", "a key or password"),
    ("export DB_PASSWORD='" + "correct horse battery'", "a key or password"),
    ("Environment=WEB_TOKEN=" + RANDOM, "a key or password"),
    ('Environment="CLIENT_SECRET_2=' + RANDOM + '"', "a key or password"),
    ("API_KEY=" + COMMIT, "a key or password"),
    ('api_key = "' + RANDOM + '"', "a key or password"),
    ('{"password": "' + RANDOM + '"}', "a key or password"),
    ("APIKEY=" + RANDOM, "a key or password"),
    ('apiKey: "' + RANDOM + '"', "a key or password"),
    ('"X-Api-Key": "' + RANDOM + '"', "a key or password"),
    ("ACCESS_TOKENS=" + RANDOM, "a key or password"),
    ('token-service: "' + RANDOM + '"', "a key or password"),
    ("MASTER_KEY=/" + "aB3+" * 6 + "==", "a key or password"),              # no path, a path has no + and no =
    ("KEY_FILE_SECRET=" + RANDOM, "a key or password"),
    ("https://user:password@example.com/web", "an address with a password"),
    ("DATABASE_URL=postgres://web:" + "hunter2@db:5432/web", "an address with a password"),
    ("API_KEY=https://alex:" + "pass%24word@example.com", "an address with a password"),
    ("postgres://web:" + "web2@db/web", "an address with a password"),
    ("https://user:" + "12345@example.com", "an address with a password"),
    ("https://user:" + "2024-abc@example.com", "an address with a password"),
    # over two lines
    (GITHUB[:12] + "\n" + GITHUB[12:], "a GitHub token"),
    ('"' + GITHUB[:12] + '" +\r\n    "' + GITHUB[12:] + '"', "a GitHub token"),
    ("The key is\n\n" + wrapped("sk" + "-" + RANDOM, 12), "an API key"),
    ("Here is the token\n" + wrapped(JWT, 60), "a JSON web token"),
    ("Here is the token\n" + wrapped(JWT, 76), "a JSON web token"),
    ("Here is the token\n" + JWT.replace(".", ".\n"), "a JSON web token"),
    ("token: >-\n" + wrapped(JWT, 60, "  "), "a JSON web token"),
    ("API_KEY=" + "abcdefgh\\\n  12345678", "a key or password"),
    ('API_KEY="' + 'abcdefgh\n12345678"', "a key or password"),
])
def test_secret_like_says_what_it_is_but_not_the_value(text, kind):
    assert secret_like("port = 8080\n" + text + "\nend") == kind


@pytest.mark.parametrize("text", [
    "", "port = 8080", COMMIT, "commit " + COMMIT, "ENGINE_COMMIT=" + COMMIT, "TOKEN_SERVICE_COMMIT=" + COMMIT,
    "API_KEY=${WEB_API_KEY_FROM_THE_VAULT}", "API_KEY=$WEB_API_KEY_FROM_THE_VAULT", "API_KEY=<from the vault, ask Sam>",
    "API_KEY=short", "API_KEY=\nANOTHER_SETTING_HERE=1", 'API_KEY=""\nOTHER="a much longer value here"',
    "tokens start with ghp" + "_ or glpat" + "-\nand are never written down", "task" + "-management-service-for-everyone",
    # names that only sound like a key
    "KEYCLOAK_URL=https://login.example.com/realms/web", "KEYCLOAK_IMAGE=registry.example.com/keycloak:26",
    "TOKENIZER=sentence-transformers", "API_KEY_FILE=keys/of/the/web/service", 'service_key_env = "WEB_SERVICE_KEY_2"',
    'keyId: "' + RANDOM + '"', "API_KEY_NAME=the-name-of-the-key", "TOKEN_URL=login.example.com/oauth",
    "SECRETS_DIR=somewhere/below/the/home", 'token-path="' + RANDOM + '"',
    "CACHE_KEY_PREFIX=web-cache-production", "KMS_KEY_ALIAS=alias/web-production", "KEY_HOST=keys.for.example.com",
    "TOKEN_TYPE=urn-ietf-params-oauth-token", 'TOKEN_SERVICE_COMMIT="' + COMMIT + '"', "token_service_commit: " + COMMIT,
    # values that are no key
    "SIGNING_KEY=secrets/web/signing.pem", 'signing_key = "secrets/web2/signing.pem"',
    "SIGNING_KEY=/etc/web/keys/signing.pem", 'signing_key = "/etc/web/keys/signing-2.pem"', "(SIGNING_KEY=/run/keys/web.pem; run)",
    "TOKEN_ENDPOINT=https://login.example.com/oauth/token", 'token_issuer = "https://login.example.com/v2"',
    "printf 'API_KEY=%s\\nOTHER_SETTING=%s\\n'", 'printf "API_KEY=%s and then a long text"',
    # addresses without a password
    "\u670d\u52a1\u5728 http://localhost:8080\uff0c@Alex \u8bf7\u786e\u8ba4", "http://localhost:8080\u3002@Alex", "(see http://localhost:8080)@Alex",
    "http://localhost:8080\u8bf7@Alex", "postgres://web:web@localhost:5432/web", "ssh://git@example.com:22/web", "http://localhost:8080\n@app.route('/')", "http://localhost:8080/@scope/web",
    "https://user:${WEB_PASSWORD}@example.com", "https://user:$WEB_PASSWORD@example.com", "https://user:<password>@example.com",
    'f"https://user:{token}@example.com"', "https://user:%s@example.com", "https://user:***@example.com", "https://user:@example.com",
    'sorted(rows, key=operator.attrgetter("created_at"))', 'key="Content-Security-Policy"', "-----BEGIN CERTIFICATE-----",
])
def test_secret_like_lets_ordinary_text_pass(text):
    assert secret_like(text) is None


VALUE = "a1B2c3D4" * 3 + "xy"


@pytest.mark.parametrize("text", [
    "API_KEY: VALUE", "password: VALUE", "password = VALUE", "API_KEY = VALUE", "  api-key: VALUE  # for web",       # YAML, INI
    "aws_secret_access_key = " + "aB3/dE+f" * 5,
    "web --password=VALUE --port 8080", 'curl -H "X-Api-Key: VALUE" example.com', "curl -H 'X-Api-Key: VALUE'",
    "https://example.com/web?access_token=VALUE", "https://example.com/web?token=VALUE&port=8080",
    "jdbc:postgresql://db/web?user=web&password=VALUE",
    "API_KEY: `VALUE`", "`API_KEY`: `VALUE`", "**API_KEY**: VALUE", "**API_KEY:** VALUE", "Password: VALUE",               # a chat
    "API_KEY\uff1aVALUE", "API_KEY\uff1aVALUE\uff0c\u8bf7\u4fdd\u5bc6", "Password: VALUE.",
    "| API_KEY | VALUE |", "| `API_KEY` | `VALUE` |", "API_KEY | VALUE",                                             # a table
    '{"body": "{\\"api_key\\": \\"VALUE\\"}"}', '"{\\\\\\"api_key\\\\\\": \\\\\\"VALUE\\\\\\"}"',             # JSON inside of JSON
    "- name: API_KEY\n  value: VALUE", '{"name": "API_KEY", "value": "VALUE"}', '"name": "API_KEY",\n    "value": "VALUE"',
    "API_KEY: " + "VALUE" * 25,
    "the API key: AIzaSyD-a1B2c3D4e5-VALUE", "API key: a1B2c3D4e5f6_VALUE", "密钥：AIzaSyD-a1B2c3D4e5-VALUE",
    "AZURE_PRIMARY_KEY=" + "aB3dE5gH7jK9mN1p/" * 5 + "qR3==",
    "the API key: " + "0a1b2c3d" * 4, "the API key: VALUE", "API key: `VALUE`", "Key: VALUE", "FILE_KEY_SECRET: VALUE", "cache_token: VALUE",
    "密码：VALUE", "密码: VALUE", "密钥是VALUE", "新的密钥是 `VALUE`，请保密", "口令=VALUE", "**令牌**：VALUE",
    "web --token VALUE --port 8080", "web --password 'VALUE'", 'web --api-key "VALUE"', "web --token \\\n    VALUE", "--api-key  VALUE",
    "Authorization: Bearer VALUE", 'curl -H "Authorization: Bearer VALUE" example.com', "authorization: bearer VALUE", "Bearer `VALUE`",
])
def test_secret_like_knows_the_usual_spellings(text):
    assert secret_like("port: 8080\n" + text.replace("VALUE", VALUE) + "\nend") == "a key or password"


@pytest.mark.parametrize("text", [
    "api_key = settings.speech_api_key", "token = hashlib.sha256(data).hexdigest()", "key = sha256_of_the_file[8:]",
    "password: please-ask-the-approver", "max_tokens: 12345678901234567890", "| API_KEY | the key of web, see chapter 2 |",
    "| TOKEN | ---------------- |", "apiKey | undefined", "key: ${{ runner.os }}-pip-3.12-cache", "token: <the token from the vault 2>",
    "password: $2b$12$abcdefghijklmnopqrstuv", "token_expires_at: 2026-12-29T10:15:00Z", "The token: see chapter 2.",
    "key: ~/.ssh/web-service_ed25519",
    "rotate the API key: services/web/web-2026.service", "signing_key: services/web/web-2026.service",
    "file_key: file_v3_00ab12cd-34ef-56ab-78cd-9012ef345678", "image_key=img_v3_02ab_12345678-9abc", "fileKey: file_v3_00ab12cd34ef",
    "Idempotency-Key: 01a2c12e-6174-7350-a6b0-354b3ee25975", "sort_key: created-at-2026-12-29",
    "cache_key: web-cache-v2-production-01", "primary_key: customer-account-2026-id", "partition_key = tenant-2026-region-eu-1",
    "PUBLIC_KEY=AAAAC3NzaC1lZDI1NTE5",
    "cache key: v1-dependencies-ubuntu-24", "key: node-modules-v2-linux-x64-cache-01", "| Key | services-web-port-8080 |",
    "Task key: WEB-2026-RELEASE-01", "restored from key: node-cache-linux-x64-npm-" + COMMIT,
    "密钥：services/web/web-2026.service", "密钥：secrets/web/token2026", "令牌：/run/secrets/web-token-01", "令牌是 web-token-service-2026",
    "密钥：/run/keys/a1B2c3D4e5f6g7H8i9",
    "https://example.com/open-apis/bot/v2/hook/xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "https://hooks.slack" + ".com/services/YOUR/WEBHOOK/URL-HERE-PLEASE", "https://hooks.slack" + ".com/services/T00000000/B00000000/" + "X" * 24,
    "CACHE_KEY=web-cache-production-v2", "key: v2-internationalization-cache-01",
    "密码：请联系管理员", "密码是什么？", "令牌：<令牌>", "密钥：$WEB_KEY_2_FOR_THE_SERVICE", "https://example.com/open-apis/bot/v2/hook/<token>",
    "web --token <token>", "web --token $TOKEN", 'web --token "$TOKEN_2_OF_THE_WEB_SERVICE"', "web --token YOUR_KEY --port 8080",
    "web --api-key YOUR_API_KEY_FOR_THE_WEB", "web --token ${TOKEN_2_OF_THE_WEB_SERVICE}", "web --token %s",
    "Authorization: Bearer <token>", "Authorization: Bearer $TOKEN", "Authorization: Bearer ${TOKEN}", "Bearer YOUR_KEY",
    "docker login --username alex --password-stdin registry2.example.com", "web --token-file run/keys/of/the/web2",
    "web --token /run/keys/web2-token", "web --key secrets/web/key2.pem", "web --tokens 12345678901234567890",
    "the token service-number-2-is-next", "the bearer of this letter", "a bearer token is valid for 24 hours", "web --token\nservice-number-2-is-next",
    "Password\uff1a\u8bf7\u8054\u7cfb\u7ba1\u7406\u5458\u83b7\u53d6\u6700\u65b0\u7684\u5bc6\u78012026\u5e74\u7248\u672c\u8bf4\u660e", "key: a1b2c3",
])
def test_secret_like_lets_ordinary_spellings_pass(text):
    assert secret_like(text) is None


@pytest.mark.parametrize("piece", [
    " ", "KEY=", "KEYTOKEN", "a=", "eyJ", "eyJ.", "ghp" + "_", "sk" + "-", "-----BEGIN " + "PRIVATE KEY", "\\\n", "\"'", "\n", "xoxb" + "-",
    "KEY =", "--token ", "Bearer ", "--KEY aB3", "-----BEGIN ", GITHUB + " ", "a\n", "eyJ\n", "gh\n", GITHUB[:12] + "\n", "://", "://a:", "https://a:b", "a-", "aB", "A", "-KEY=/", "KEY=%s",
])
def test_secret_like_stays_fast_on_hostile_text(piece):
    started = time.monotonic()
    secret_like(piece * (200_000 // len(piece)))
    assert time.monotonic() - started < 10       # a slow pattern would need minutes


# --- what a turn changed --------------------------------------------------

BEFORE = {"settings.toml": b"port = 8080\n", "web/logo.png": b"\x89PNG\xff\x00", "web/a.txt": b"one\n", "docs/a.md": b"a\n"}
EDITABLE = ["web/", "settings.toml"]


def test_changed_files_are_the_new_and_the_changed_ones():
    after = BEFORE | {"settings.toml": b"port = 8081\r\n", "web/new/b.txt": "\u4f60\u597d \u2764\ufe0f".encode()}
    assert changed_files(BEFORE, after, EDITABLE) == {"settings.toml": "port = 8081\r\n",
                                                      "web/new/b.txt": "\u4f60\u597d \u2764\ufe0f"}
    assert changed_files(BEFORE, dict(BEFORE), EDITABLE) == {}


@pytest.mark.parametrize("change, reason", [
    ({"docs/a.md": b"b\n"}, "docs/a.md is outside"),
    ({"web": b"b\n"}, "web is outside"),
    ({"web2/a.txt": b"b\n"}, "web2/a.txt is outside"),
    ({"settings.toml.bak": b"b\n"}, "settings.toml.bak is outside"),
    ({"web/a.txt": b"\xff\xfe"}, "web/a.txt is not UTF-8 text"),
    ({"web/a.txt": "text".encode("utf-16-le")}, "web/a.txt is not UTF-8 text"),
    ({"web/a.txt": b"1" * 200_001}, "200 KB"),
    ({"web/a.txt": b"1" * 100_000, "web/b.txt": b"1" * 100_001}, "200 KB"),
    ({"web/a.txt": b"1" * 100_000, "web/b.txt": b"1" * 100_000}, None),
])
def test_changed_files_rejects(change, reason):
    if reason is None:
        assert len(changed_files(BEFORE, BEFORE | change, EDITABLE)) == len(change)
        return
    with pytest.raises(Rejected, match=reason):
        changed_files(BEFORE, BEFORE | change, EDITABLE)


def test_changed_files_rejects_a_deleted_file():
    with pytest.raises(Rejected, match="web/a.txt was deleted"):
        changed_files(BEFORE, {name: content for name, content in BEFORE.items() if name != "web/a.txt"}, EDITABLE)


@pytest.mark.parametrize("editable", [[], [""], ["/"], ["."]])
def test_nothing_is_editable_without_a_name(editable):
    with pytest.raises(Rejected, match="is outside"):
        changed_files({}, {"a": b"1"}, editable)


@pytest.mark.parametrize("before, after, where", [
    ("", "port = 8080\n# all fine \u202e\n", "line 2: RIGHT-TO-LEFT OVERRIDE"),
    ("", "\ufeffport = 8080\n", "line 1: ZERO WIDTH NO-BREAK SPACE"),
    ("a\nb\n", "a\r\nb\u00ad\r\n", "line 2: SOFT HYPHEN"),
    ("", "a\u3164b", "line 1: HANGUL FILLER"), ("", "a\u2800b", "line 1: BRAILLE PATTERN BLANK"),
    ("", "a\n\U000e0100", "line 2: VARIATION SELECTOR-17"),
    ("a\u200b\n", "a\u2066\n", "line 1: LEFT-TO-RIGHT ISOLATE"),
    ("a\u200b\n", "a\u200b\nb\u200b\n", "line 2: ZERO WIDTH SPACE"),        # one more of the same
    ("x\na\u200b\n", "x\na\u200b\ny\nb\u200b\n", "line 4: ZERO WIDTH SPACE"),
    ("a\u200b\n", "a\u200b\na\u200b\n", "line 1: ZERO WIDTH SPACE"),        # the same line twice
])
def test_changed_files_rejects_a_new_hidden_character(before, after, where):
    with pytest.raises(Rejected, match=f"^web/a has a hidden character in {where}. ") as caught:
        changed_files({"web/a": before.encode()}, {"web/a": after.encode()}, EDITABLE)
    assert str(caught.value).isprintable()


@pytest.mark.parametrize("before, after", [
    ("\ufeffport = 8080\n", "\ufeffport = 8081\n"), ("a\u200b\nb\n", "a\u200b\nc\n"), ("a\u200b\nb\u202e", "a\nb"),
])
def test_a_hidden_character_that_was_there_before_may_stay(before, after):
    assert changed_files({"web/a": before.encode()}, {"web/a": after.encode()}, EDITABLE) == {"web/a": after}


def test_a_key_that_was_in_the_file_before_may_stay():
    old = f"token = {GITHUB}\n{BLOCK % 'MIIEow'}port = 8080\n"
    new = old.replace("8080", "8081").replace("token", "# in use\ntoken")
    assert changed_files({"settings.toml": old.encode()}, {"settings.toml": new.encode()}, EDITABLE) \
        == {"settings.toml": new}


def test_a_change_beside_a_known_key_is_no_new_key():
    before, after = f"x = {GITHUB}\nport = 1\n", f"x = {GITHUB}\nhost = 1\n"
    assert changed_files({"web/a": before.encode()}, {"web/a": after.encode()}, EDITABLE) == {"web/a": after}


@pytest.mark.parametrize("before, after, kind", [
    ({}, {"web/a": f"token = {GITHUB}"}, "a GitHub token"),
    ({"web/a": f"x = {GITHUB}"}, {"web/a": f"x = {GITHUB}9"}, "a GitHub token"),
    ({"web/a": f"x = {GITHUB}", "web/b": ""}, {"web/a": f"x = {GITHUB}", "web/b": GITHUB}, "a GitHub token"),
    ({"web/a": BLOCK % "MIIEow"}, {"web/a": BLOCK % "MIIEox"}, "a private key"),
    ({"web/a": BLOCK % "MIIEow"}, {"web/a": BLOCK % "MIIEow" + BLOCK % "MIIEox"}, "a private key"),
    ({"web/a": "API_KEY=" + RANDOM}, {"web/a": "API_KEY=" + RANDOM[::-1]}, "a key or password"),
])
def test_changed_files_rejects_a_new_key_without_showing_it(before, after, kind):
    before, after = ({name: text.encode() for name, text in files.items()} for files in (before, after))
    with pytest.raises(Rejected, match=f"^web/[ab] contains .* {kind}") as caught:
        changed_files(before, after, EDITABLE)
    assert RANDOM not in str(caught.value) and RANDOM[::-1] not in str(caught.value) and "MIIE" not in str(caught.value)


# --- the answer -----------------------------------------------------------

RESTART = {"name": "restart", "args": [{"name": "service", "value": "web"}, {"name": "why", "value": ""}]}


def answer(action, **fields):
    return {"action": action, "text": "", "look": None, "query": None, "person": None, "task": None,
            "operations": None, "updates": []} | fields


def update(number=None, **fields):
    return {"number": number, "what": None, "topic": None, "who": None, "state": None, "next": None} | fields


def test_one_answer_changes_only_so_many_entries_of_the_list():
    """One message could fill the list with hundreds otherwise."""
    twenty = [update(what=f"Test page {number}") for number in range(20)]
    assert len(action_of(answer("reply", text="Done.", updates=twenty))["updates"]) == 20
    with pytest.raises(Rejected, match="at most 20 entries"):
        action_of(answer("reply", text="Done.", updates=[*twenty, update(what="One more")]))


def objects(schema):
    """Every object of a format, on every level."""
    if isinstance(schema, dict) and schema.get("type") == "object":
        yield schema
    for part in schema.values() if isinstance(schema, dict) else schema if isinstance(schema, list) else ():
        yield from objects(part)


def test_the_answer_format_requires_every_field_on_every_level():
    found = list(objects(ACTION_SCHEMA))
    assert found[0] is ACTION_SCHEMA and len(found) == 5     # the answer, look, operation, argument, update
    for level in found:
        assert level["required"] == list(level["properties"]) and level["additionalProperties"] is False


@pytest.mark.parametrize("raw, action", [
    ({"action": "reply", "text": "The port is 8080."}, {"text": "The port is 8080."}),
    (answer("reply", text='{"action": "finish"}', look={"name": "a", "argument": "b"}, task=3),
     {"text": '{"action": "finish"}'}),
    (answer("inspect", look={"name": "port", "argument": ""}), {"text": "", "look": {"name": "port", "argument": ""}}),
    (answer("search_team", query="port"), {"text": "", "query": "port"}),
    (answer("wait", text="Which port?", person="ou_alex"), {"text": "Which port?", "person": "ou_alex"}),
    (answer("finish", text="Done"), {"text": "Done"}),
    (answer("switch", task=7), {"text": "", "task": 7}),
    (answer("propose_plan", text="Restart web", operations=[RESTART]),
     {"text": "Restart web", "operations": [{"name": "restart", "args": {"service": "web", "why": ""}}]}),
])
def test_action_of_keeps_only_what_belongs_to_the_action(raw, action):
    assert action_of(raw) == {"action": raw["action"], "updates": []} | action


def test_no_text_of_an_answer_is_endless():
    assert action_of(answer("reply", text="x" * 200_000))
    for raw in (answer("reply", text="x" * 200_001), answer("reply", text="x", updates=[update(3, next="x" * 200_001)])):
        with pytest.raises(Rejected, match="is longer than 200,000 characters"):
            action_of(raw)


def test_updates_come_with_every_action():
    updates = [update(what="Open port 8080", state="planned"), update(3, state="done")]
    assert action_of(answer("switch", task=7, updates=updates))["updates"] == updates


@pytest.mark.parametrize("raw", [
    None, 7, [], {}, [answer("reply", text="x")], json.dumps(answer("reply", text="x")),
    answer("run", text="x"), answer(None, text="x"), answer(["reply"], text="x"),
    answer("reply"), answer("reply", text=" \n"), answer("reply", text=7), answer("reply", text=None),
    answer("reply", text="x", approved=True), answer("reply", text="x", look="port"),
    answer("reply", text="x", updates=None), answer("reply", text="x", updates=[{}]),
    answer("reply", text="x", updates=[update(True, state="done")]),
    answer("reply", text="x", updates=[update(3.0, state="done")]),
    answer("reply", text="x", updates=[update(2 ** 70, state="done")]),
    answer("reply", text="x", updates=[update(state="done")]),              # a new entry that says nothing
    answer("reply", text="x", updates=[update(3, state="approved")]),
    answer("reply", text="x", updates=[update(3, approved=True)]),
    answer("inspect"), answer("inspect", look={"name": "port"}), answer("inspect", look={"name": "port", "argument": 8080}),
    answer("search_team"), answer("search_team", query=" "),
    answer("wait", text="Which port?"), answer("wait", person="ou_alex"), answer("finish"),
    answer("switch"), answer("switch", task="7"), answer("switch", task=0), answer("switch", task=-1),
    answer("propose_plan", operations=[RESTART]), answer("propose_plan", text="x"),
    answer("propose_plan", text="x", operations=[]),
    answer("propose_plan", text="x", operations=[RESTART | {"args": {"service": "web"}}]),
    answer("propose_plan", text="x", operations=[RESTART | {"approved": True}]),
    answer("propose_plan", text="x", operations=[RESTART | {"args": RESTART["args"] * 2}]),
    answer("propose_plan", text="x", operations=[RESTART | {"args": [{"name": "service", "value": ["web"]}]}]),
])
def test_action_of_rejects(raw):
    with pytest.raises(Rejected) as caught:
        action_of(raw)
    assert "approved" not in str(caught.value)


# --- one turn -------------------------------------------------------------

LAUNCHER = """
import json, os, pathlib, subprocess, sys, time
here, call = pathlib.Path(__file__).parent, sys.argv[1]
(here / f"{call}.in").write_bytes(sys.stdin.buffer.read())
with open(here / "calls", "a") as calls:
    calls.write(json.dumps([sys.argv[1:], sorted(os.environ)]) + "\\n")
if (here / f"{call}.py").exists():
    exec((here / f"{call}.py").read_text())
"""


class Launcher:
    """A program that stands in for the launcher. What it does for a call is a piece of Python."""

    def __init__(self, folder):
        self.folder = folder
        (folder / "launcher.py").write_text(LAUNCHER)
        self.command = [sys.executable, "-I", str(folder / "launcher.py")]

    def does(self, call, code):
        (self.folder / f"{call}.py").write_text(code)

    def prints(self, call, output, said="", code=0):
        (self.folder / f"{call}.out").write_bytes(output if isinstance(output, bytes) else output.encode())
        self.does(call, f"sys.stdout.buffer.write((here / '{call}.out').read_bytes())\n"
                        f"sys.stderr.write({said!r})\nsys.exit({code})")

    def got(self, call):
        return (self.folder / f"{call}.in").read_bytes()

    def calls(self):
        return [json.loads(line)[0] for line in (self.folder / "calls").read_text().splitlines()]


@pytest.fixture
def launcher(tmp_path):
    return Launcher(tmp_path)


@pytest.fixture
def made(launcher):
    return Worker(launcher.command, model="model-1", seconds=30)


SESSION = "01a2c12e-6174-7350-a6b0-354b3ee25975"
RECORDED = r"""{"type":"thread.started","thread_id":"01a2c12e-6174-7350-a6b0-354b3ee25975"}
{"type":"turn.started"}
{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"I'll check the current port."}}
{"type":"item.started","item":{"id":"item_1","type":"command_execution","command":"/bin/bash -lc \"rg port settings.toml\"","aggregated_output":"","exit_code":null,"status":"in_progress"}}
{"type":"item.completed","item":{"id":"item_1","type":"command_execution","command":"/bin/bash -lc \"rg port settings.toml\"","aggregated_output":"1:port = 8080\n","exit_code":0,"status":"completed"}}
{"type":"item.completed","item":{"id":"item_3","type":"agent_message","text":"{\"action\":\"reply\",\"text\":\"The port is 8080.\"}"}}
{"type":"turn.completed","usage":{"input_tokens":37244,"cached_input_tokens":24694,"cache_write_input_tokens":0,"output_tokens":198,"reasoning_output_tokens":21}}
"""
REPLY = Turn({"action": "reply", "text": "The port is 8080.", "updates": []}, SESSION, 37442)


def events(text, session=SESSION, usage={"input_tokens": 5, "output_tokens": 2}):
    return "\n".join(map(json.dumps, [{"type": "thread.started", "thread_id": session},
                                      {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                                      {"type": "turn.completed", "usage": usage}]))


def test_a_turn_reads_the_recorded_events(launcher, made, monkeypatch):
    monkeypatch.setenv("CONTROLLER_KEY", "private")
    launcher.prints("turn", RECORDED)
    assert made.turn(7, "Which port?\n\u4f60\u597d") == REPLY
    assert made.turn(7, "And now?", SESSION) == REPLY
    assert launcher.calls() == [["turn", "7"], ["turn", "7", SESSION]]
    assert json.loads(launcher.got("turn")) == {"prompt": "And now?", "schema": ACTION_SCHEMA, "model": "model-1",
                                                "effort": "medium"}
    assert "CONTROLLER_KEY" not in (launcher.folder / "calls").read_text()


def test_a_turn_in_another_format_is_checked_too(launcher, made):
    notes = worker.fields(notes=worker.many(worker.TEXT))
    launcher.prints("turn", events('{"notes": ["Opens port 8080"]}'))
    assert made.turn(7, "Look", schema=notes) == Turn({"notes": ["Opens port 8080"]}, SESSION, 7)
    launcher.prints("turn", events('{"notes": "Opens port 8080"}'))
    with pytest.raises(Rejected, match="`notes` has the wrong type"):
        made.turn(7, "Look", schema=notes)


def test_half_a_character_is_replaced_in_every_string(launcher, made):
    def said(text):
        restart = {"name": text, "args": [{"name": "service", "value": text}]}
        return answer("propose_plan", text=text, operations=[restart], updates=[update(3, next=text)])
    launcher.prints("turn", events(json.dumps(said("hi \ud83d"))))
    assert made.turn(7, "Look").action == action_of(said("hi \ufffd")) == action_of(said("hi \ud83d"))
    assert action_of(said("hi \U0001f600"))["text"] == "hi \U0001f600"
    launcher.prints("turn", events(json.dumps({"notes": ["hi \ud83d"]})))
    notes = worker.fields(notes=worker.many(worker.TEXT))
    assert made.turn(7, "Look", schema=notes).action == {"notes": ["hi \ufffd"]}


@pytest.mark.parametrize("text", [
    '{"action": "reply", "text": "x", "approved": true}', '{"action": "reply", "text": 7}', "[]", "null",
    json.dumps(RECORDED.splitlines()[5]), json.dumps(json.dumps(answer("reply", text="x"))),
])
def test_an_answer_that_does_not_fit_keeps_its_session(launcher, made, text):
    launcher.prints("turn", events(text))
    with pytest.raises(Rejected) as caught:
        made.turn(7, "Look")
    assert (caught.value.session, caught.value.tokens) == (SESSION, 7)


GOOD_TEXT = '{"action": "reply", "text": "x"}'


@pytest.mark.parametrize("output, code", [
    ("", 0), (RECORDED[:-60], 0), (RECORDED.rsplit("\n", 2)[0], 0),         # nothing, half a line, no end
    (RECORDED, 1), (RECORDED, 3), ("", 75), ("", 124),
    ('{"type":"turn.failed","error":{"message":"/private"}}\n' + RECORDED, 0),
    ("/private\n" + RECORDED, 0), ("7\n" + RECORDED, 0), ('{"type":"item.completed","item":7}\n' + RECORDED, 0),
    (b"\xff\xfe\n" + RECORDED.encode(), 0),
    (events("/private"), 0), (events(""), 0), (events(None), 0), (events({}), 0), (events("[" * 100_000), 0),
    (events('{"action": "reply", "task": ' + "9" * 5000 + "}"), 0),
    (events(GOOD_TEXT, session="--help"), 0), (events(GOOD_TEXT, session=None), 0), (events(GOOD_TEXT, session=SESSION + "\n"), 0),
    (events(GOOD_TEXT, usage=None), 0), (events(GOOD_TEXT, usage={"input_tokens": "5", "output_tokens": "2"}), 0),
], ids=range(23))
def test_a_turn_without_a_usable_end_says_so_in_neutral_words(launcher, made, output, code):
    launcher.prints("turn", output, "/private no rollout" * (code == 1), code)
    with pytest.raises(WorkerError) as caught:
        made.turn(7, "Look")
    assert type(caught.value) is WorkerError and "/" not in str(caught.value) and caught.value.__cause__ is None


def test_a_session_is_lost_only_with_exit_code_1(launcher, made):
    launcher.prints("turn", "", "Error: no rollout found", 2)
    with pytest.raises(WorkerError) as caught:
        made.turn(7, "Look", SESSION)
    assert type(caught.value) is WorkerError


@pytest.mark.parametrize("said, reason", [
    ("this user runs other processes, the end of a turn would end them\n",
     ": this user runs other processes, the end of a turn would end them"),
    ("the settings are for another user\n", ": the settings are for another user"),
    ("cannot use /private/web\nsecond line\n", ": cannot use ... second line"),
    ("wrong key " + GITHUB, "."), ("", "."),
], ids=range(5))
def test_a_refused_turn_says_why(launcher, made, said, reason):
    launcher.prints("turn", "", said, 2)
    with pytest.raises(WorkerError) as caught:
        made.turn(7, "Look")
    assert str(caught.value) == "The worker refused this turn" + reason


def error(text, kind="error"):
    return json.dumps({"type": kind} | ({"message": text} if kind == "error" else {"error": {"message": text}})) + "\n"


def test_an_error_on_the_way_does_not_end_the_turn(launcher, made):
    start, rest = RECORDED.split("\n", 1)
    launcher.prints("turn", f'{start}\n{error("Reconnecting... 1/5")}{{"type": "error"}}\n{rest}{error("late")}')
    assert made.turn(7, "Look") == REPLY


@pytest.mark.parametrize("output, code, reason", [
    (error("Reconnecting... 1/5") + error("Usage limit reached.\nTry again at 3 PM."), 1, " Usage limit reached. Try again at 3 PM."),
    (error("Stream closed"), 0, " Stream closed"),
    (error("Stream closed") + '{"type":"item.comp', 0, " Stream closed"),
    (error("Stream closed") + error("Usage limit reached.", "turn.failed"), 1, " Usage limit reached."),
    (error("Stream closed") + error(None, "turn.failed"), 1, " Stream closed"),
    (error("Stream closed") + '{"type":"turn.failed","error":"x"}', 1, " Stream closed"),
    (error("Stream closed") + RECORDED, 1, " Stream closed"),
    (error("cannot read /srv/worker/auth.json, ~/.codex/x or file:///srv/y"), 1, " cannot read ... ... or ..."),
    (error("in repo/settings.toml, x/srv/worker, (/srv), a/b/c"), 1, " in ... ... ... ..."),
    (error("I/O or TLS/SSL error, see (https://example.com/limits)"), 1, " I/O or TLS/SSL error, see (https://example.com/limits)"),
    (error("a\u202eb \ud83d \x1b[31m\u2028c"), 1, " a b [31m c"),
    (error("wrong key " + GITHUB), 1, ""), (error("x" * 1000), 1, " " + "x" * 200),
    (error("- " * 200_000), 1, " " + "- " * 99 + "-"),                      # would take hours without a limit
    (error(None), 1, ""), (error(7), 1, ""), (error({"a": 1}), 1, ""), ('{"type":"error"}', 1, ""),
], ids=range(18))
def test_the_last_error_is_the_reason_if_the_turn_fails(launcher, made, output, code, reason):
    launcher.prints("turn", output, code=code)
    with pytest.raises(WorkerError) as caught:
        made.turn(7, "Look")
    assert str(caught.value) == "The model did not finish this turn." + reason


def test_a_long_error_is_cut_before_it_is_searched():
    started = time.monotonic()
    assert worker._reason({"message": " ".join(f"ghp_{number:036d}" for number in range(100_000))}) == ""
    assert time.monotonic() - started < 1


def test_a_passed_error_is_not_the_reason_for_an_unusable_answer(launcher, made):
    launcher.prints("turn", error("Reconnecting... 1/5") + events("no JSON"))
    with pytest.raises(WorkerError, match="^The model's answer could not be read.$"):
        made.turn(7, "Look")


def test_a_lost_session_is_told_apart(launcher, made):
    launcher.prints("turn", "", "Error: thread/resume: thread/resume failed: no rollout found for thread id "
                                "00000000-0000-0000-0000-000000000000 (code -32600)", 1)
    with pytest.raises(SessionLost):
        made.turn(7, "Look", "00000000-0000-0000-0000-000000000000")


# --- a launcher that does not end by itself -------------------------------

CHILD = """
child = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(15, signal.SIG_IGN); time.sleep(60)"])
(here / "pids.new").write_text(f"{child.pid} {os.getpid()}")
(here / "pids.new").rename(here / "pids")
"""
KILL = """
for pid in (here / "pids").read_text().split():
    try:
        os.kill(int(pid), 9)
    except ProcessLookupError:
        pass
"""


def assert_gone(launcher):
    """The launcher and its child are dead."""
    until = time.monotonic() + 10
    for pid in map(int, (launcher.folder / "pids").read_text().split()):
        with pytest.raises(ProcessLookupError):
            while time.monotonic() < until:
                os.kill(pid, 0)
                time.sleep(.02)


def test_a_turn_that_never_ends_is_stopped(launcher):
    launcher.does("turn", CHILD + "print('{', flush=True); time.sleep(60)")
    with pytest.raises(WorkerError, match="too long"):
        Worker(launcher.command, model="model-1", seconds=3).turn(7, "Look")
    assert_gone(launcher)
    assert launcher.calls() == [["turn", "7"], ["stop"]]


def test_a_child_that_outlives_the_launcher_neither_delays_the_answer_nor_survives(launcher, made):
    launcher.does("turn", CHILD + f"print({RECORDED!r})")
    started = time.monotonic()
    assert made.turn(7, "Look") == REPLY
    assert time.monotonic() - started < 15
    assert_gone(launcher)


def test_what_a_launcher_wrote_just_before_its_end_is_read(launcher, made, monkeypatch):
    launcher.does("turn", f"while not (here / 'go').exists():\n    time.sleep(.01)\nprint({RECORDED!r})")
    started = []

    class Popen(subprocess.Popen):
        def __init__(self, *args, **more):
            super().__init__(*args, **more)
            started.append(self)

    class Late(selectors.DefaultSelector):
        """Sees nothing the first time. Before its caller goes on, the launcher writes and ends."""
        def select(self, timeout=None):
            if (launcher.folder / "go").exists():
                return super().select(timeout)
            (launcher.folder / "go").touch()
            started[0].wait()
            return []
    monkeypatch.setattr(subprocess, "Popen", Popen)
    monkeypatch.setattr(selectors, "DefaultSelector", Late)
    assert made.turn(7, "Look") == REPLY


@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
def test_a_turn_that_floods_its_output_is_stopped_long_before_the_limit_for_files(launcher, made, monkeypatch, pipe):
    assert worker.TALK_LIMIT <= worker.LIMIT / 5
    launcher.does("turn", CHILD + f"while True: sys.{pipe}.write('x' * 10_000)")
    with pytest.raises(WorkerError, match="too much"):
        made.turn(7, "Look")
    assert_gone(launcher)


@pytest.mark.parametrize("of_another_user", [False, True])
def test_stop_from_another_thread_ends_the_turn(launcher, made, monkeypatch, of_another_user):
    launcher.does("turn", CHILD + "time.sleep(60)")
    if of_another_user:                    # as under sudo: only the launcher's own stop reaches the turn
        launcher.does("stop", KILL)

        def refused(*args):
            raise PermissionError
        monkeypatch.setattr(os, "killpg", refused)
    raised = []

    def turn():
        try:
            made.turn(7, "Look")
        except WorkerError as error:
            raised.append(str(error))
    thread = threading.Thread(target=turn)
    thread.start()
    while not (launcher.folder / "pids").exists():
        time.sleep(.01)
    made.stop()
    thread.join(20)
    assert raised == ["The model was stopped."]
    assert_gone(launcher)
    monkeypatch.undo()
    launcher.prints("turn", RECORDED)
    assert made.turn(7, "Go on") == REPLY


def test_a_stop_that_fails_is_reported(launcher, made):
    launcher.prints("stop", "", "/private", 1)
    with pytest.raises(WorkerError, match="^The worker could not be stopped.$"):
        made.stop()


# --- files, cleaning up and the check -------------------------------------

def test_put_sends_a_tar_and_files_reads_one(launcher, made):
    made.put(7, {"repo/settings.toml": b"port = 8080\n"})
    assert unpack(launcher.got("put")) == {"repo/settings.toml": b"port = 8080\n"}
    launcher.prints("get", tar(entry(".", type=tarfile.DIRTYPE), entry("./settings.toml", b"port = 8081\n")))
    assert made.files(7) == {"settings.toml": b"port = 8081\n"}
    assert launcher.calls() == [["put", "7"], ["get", "7"]]


@pytest.mark.parametrize("bad", [entry("a", type=tarfile.SYMTYPE, linkname="/private"),
                                 entry(".", type=tarfile.SYMTYPE, linkname="/private")])
def test_files_rejects_a_link(launcher, made, bad):
    launcher.prints("get", tar(bad))
    with pytest.raises(Rejected, match="is a link"):
        made.files(7)


def test_files_that_cannot_be_read_are_a_reason_for_the_model(launcher, made):
    launcher.prints("get", GOOD, "PermissionError: '/private'", 1)
    with pytest.raises(Rejected, match="^A file or folder under repo/ cannot be read. Make it readable again.$"):
        made.files(7)


def test_a_missing_folder_is_told_apart(launcher, made):
    launcher.prints("get", "", "no such task\n", 2)
    with pytest.raises(NoFolder, match="^The files for this conversation are gone. Please write again and I will fetch them.$"):
        made.files(7)


@pytest.mark.parametrize("said, code", [("the settings are for another user\n", 2), ("no such task\n", 3), ("", 2), ("", 75)])
def test_a_failed_read_is_no_missing_folder(launcher, made, said, code):
    launcher.prints("get", "", said, code)
    with pytest.raises(WorkerError) as caught:
        made.files(7)
    assert type(caught.value) is WorkerError


def test_a_launcher_that_fails_itself_is_not_blamed_on_a_file(launcher, made):
    launcher.prints("get", "", "sudo: a password is required", 1)
    with pytest.raises(WorkerError, match="^The worker did not return the files.$"):
        made.files(7)


def test_a_turn_without_a_folder_is_told_apart_too(launcher, made):
    launcher.prints("turn", "", "no such task\n", 2)
    with pytest.raises(NoFolder, match="^The files for this conversation are gone. Please write again and I will fetch them.$"):
        made.turn(7, "Look")


def test_the_events_of_a_turn_have_their_own_limit(launcher, made):
    much = {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "x" * worker.TALK_LIMIT}}
    launcher.prints("turn", json.dumps(much) + "\n" + RECORDED)
    with pytest.raises(WorkerError, match="wrote too much"):
        made.turn(7, "Look")


def test_files_can_be_larger_than_what_a_turn_says(launcher, made):
    launcher.prints("get", pack({"a": bytes(worker.TALK_LIMIT)}))
    assert len(made.files(7)["a"]) == worker.TALK_LIMIT


def test_files_without_an_end_are_a_reason_for_the_model(launcher, made, monkeypatch):
    monkeypatch.setattr(worker, "LIMIT", 200_000)
    launcher.does("get", CHILD + "while True: sys.stdout.buffer.write(bytes(10_000))")
    with pytest.raises(Rejected, match="50 MB"):
        made.files(7)
    assert_gone(launcher)


def test_drop_names_the_session_if_there_is_one(launcher, made):
    made.drop(7)
    made.drop(7, SESSION)
    assert launcher.calls() == [["drop", "7"], ["drop", "7", SESSION]]


@pytest.mark.parametrize("call", [
    lambda made: made.put(7, {}), lambda made: made.files(7), lambda made: made.drop(7), lambda made: made.turn(7, "Look"),
])
def test_what_fails_says_so_in_neutral_words(launcher, made, call):
    for name in ("put", "get", "drop", "turn"):
        launcher.prints(name, GOOD, "/private", 2)
    for one in (made, Worker(["/private/program"], model="model-1")):
        with pytest.raises(WorkerError) as caught:
            call(one)
        assert "/" not in str(caught.value)


@pytest.mark.parametrize("code, text", [(75, "The worker is busy right now. Please try again in a moment."),
                                        (124, "The worker took too long and was stopped.")])
@pytest.mark.parametrize("call", [
    lambda made: made.put(7, {}), lambda made: made.files(7), lambda made: made.drop(7),
], ids=["put", "files", "drop"])
def test_a_busy_or_a_slow_worker_says_so(launcher, made, call, code, text):
    for name in ("put", "get", "drop"):
        launcher.prints(name, GOOD, "/private", code)
    with pytest.raises(WorkerError) as caught:
        call(made)
    assert str(caught.value) == text


def test_prune_names_whole_days_and_says_when_something_stayed(launcher, made):
    launcher.does("prune", "sys.exit(sys.argv[-1] != '30')")
    made.prune(30.4)
    with pytest.raises(WorkerError, match="did not delete"):
        made.prune(0.2)


@pytest.mark.parametrize("code, text", [
    (75, "The worker is busy with another turn."), (124, "The model took too long and was stopped."),
    (123, "The work used too much space on the disk and was stopped."),
    (122, "The disk is nearly full, so the work was stopped.")])
def test_a_turn_that_the_launcher_ended_says_why(launcher, made, code, text):
    launcher.prints("turn", "", "/private", code)
    with pytest.raises(WorkerError) as caught:
        made.turn(7, "Look")
    assert str(caught.value) == text


FAILED = ["The check of the worker failed."]
SUM = hashlib.sha256(Path(worker.__file__).with_name("launcher.py").read_bytes()).hexdigest()


@pytest.mark.parametrize("output, code, problems", [
    ('{"version": "0.167.0", "login": true, "problems": []}', 0, []),
    ('{"version": null, "login": false, "problems": []}', 0, ["The model is not logged in."]),
    ('{"version": "0.167.0", "login": true, "problems": ["network"]}', 1, ["network"]),
    ('{"version": "0.167.0", "login": false, "problems": ["network"]}', 0, ["network", "The model is not logged in."]),
    ('{"version": "0.167.0", "login": true, "problems": []}', 1, FAILED),
    ("", 0, FAILED), ("{", 0, FAILED), ("[]", 0, FAILED), ("null", 0, FAILED), ("[" * 100_000, 0, FAILED),
    ('{"login": true}', 0, FAILED), ('{"problems": []}', 0, FAILED), ('{"login": 1, "problems": []}', 0, FAILED),
    ('{"login": "yes", "problems": []}', 0, FAILED), ('{"login": true, "problems": ""}', 0, FAILED),
    ('{"login": true, "problems": null}', 0, FAILED), ('{"login": true, "problems": {}}', 0, FAILED),
], ids=range(17))
def test_only_a_clean_check_is_empty(launcher, made, output, code, problems):
    launcher.prints("check", output.replace("{", f'{{"launcher": "{SUM}", ', 1), code=code)
    assert made.check() == problems


@pytest.mark.parametrize("told", ["", '"launcher": "0123", '], ids=["from before", "another one"])
def test_a_launcher_of_another_version_is_named(launcher, made, told):
    """It holds the limits, and an update of the service does not replace it."""
    launcher.prints("check", f'{{{told}"version": "0.167.0", "login": true, "problems": []}}')
    assert made.check() == ["The launcher on this machine is another version than this service, install launcher.py "
                            "again."]


def test_a_check_without_a_launcher_is_not_safe():
    assert Worker(["/private/program"], model="model-1").check() == FAILED


# --- a worker with a user of its own --------------------------------------
# There the end of a turn, and a stop, end everything that this user runs. So a stop can be ended too.

@pytest.mark.parametrize("end", ["os.kill(os.getpid(), 9)", "sys.exit(137)"])
def test_a_stop_that_is_ended_is_repeated(launcher, made, end):
    launcher.does("stop", f"if not (here / 'once').exists():\n    (here / 'once').touch()\n    {end}")
    made.stop()
    assert launcher.calls() == [["stop"], ["stop"]]


def test_a_stop_that_is_always_ended_has_failed(launcher, made):
    launcher.prints("stop", "", code=137)
    with pytest.raises(WorkerError, match="could not be stopped"):
        made.stop()


SLOW_STOP = "(here / 'stopping').touch(); time.sleep(.5); (here / 'stopping').unlink()"


def in_background(launcher, stop):
    """Starts a stop and returns when it runs."""
    thread = threading.Thread(target=stop)
    thread.start()
    while not (launcher.folder / "stopping").exists():
        time.sleep(.01)
    return thread


@pytest.mark.parametrize("call", [
    lambda made: made.put(7, {}), lambda made: made.files(7), lambda made: made.drop(7), lambda made: made.turn(7, "Look"),
    lambda made: made.stop(),
], ids=["put", "files", "drop", "turn", "stop"])
def test_no_call_starts_while_a_stop_runs(launcher, made, call):
    beside = "if (here / 'stopping').exists():\n    sys.exit(1)\n"
    launcher.does("stop", beside + SLOW_STOP)
    for name, output in (("put", b""), ("get", GOOD), ("drop", b""), ("turn", RECORDED.encode())):
        launcher.does(name, beside + f"sys.stdout.buffer.write({output!r})")
    thread = in_background(launcher, made.stop)
    call(made)
    thread.join()


def test_a_stop_waits_for_a_call_that_runs(launcher, made):
    launcher.does("put", "(here / 'putting').touch(); time.sleep(.5); (here / 'putting').unlink()")
    launcher.does("stop", "if (here / 'putting').exists():\n    sys.exit(1)")
    thread = threading.Thread(target=lambda: made.put(7, {}))
    thread.start()
    while not (launcher.folder / "putting").exists():
        time.sleep(.01)
    made.stop()
    thread.join()
    assert launcher.calls() == [["put", "7"], ["stop"]]


def test_a_stop_counts_for_a_turn_that_waits_to_start(launcher, made):
    launcher.does("stop", SLOW_STOP)
    launcher.does("turn", "time.sleep(60)")
    first = in_background(launcher, made.stop)
    lock, waits, here = made._alone, threading.Event(), threading.current_thread()

    class Watched:
        def __enter__(self):
            if threading.current_thread() is here:
                waits.set()
            lock.acquire()

        def __exit__(self, *error):
            lock.release()
    made._alone = Watched()
    second = threading.Thread(target=lambda: (waits.wait(), made.stop()))
    second.start()
    with pytest.raises(WorkerError, match="^The model was stopped.$"):
        made.turn(7, "Look")
    first.join()
    second.join()

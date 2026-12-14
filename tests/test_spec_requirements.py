"""Requirement-level QA suite.

Every test asserts behaviour promised by CLAUDE.md (hard rules 1-6) or docs/usage.md, not how the
code happens to work. Sections follow the rules: key resolution, hard files, soft files, secrets,
idempotence/atomicity, multi-file handling, boot sync, CLI, packaging. A failure here means the
implementation breaks the spec (or the spec needs a decision recorded in docs/usage.md).
"""
import ast
import enum
import logging
import random
import re
import sys
import uuid
from pathlib import Path
from typing import ClassVar, Dict, List, Optional, Union

import pytest
from pydantic import AliasChoices, AliasPath, Field, SecretBytes, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

import pydantic_env_manager
from pydantic_env_manager import EnvManagedSettings, check_env, sync_env
from pydantic_env_manager.cli import main
from pydantic_env_manager.envfile import EXTRAS_HEADING, keys_in, merge
from pydantic_env_manager.schema import collect

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "pydantic_env_manager"
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


def w(path: Path, text: str) -> Path:
    """Write exact bytes (no newline translation on Windows)."""
    path.write_bytes(text.encode("utf-8"))
    return path


def r(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def keys(cls) -> List[str]:
    return [s.key for s in collect(cls)]


def snapshot(folder: Path) -> Dict[str, tuple]:
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(folder.iterdir()) if p.is_file()}


class M(BaseSettings):
    """Two plain optional fields: the smallest useful merge target."""

    model_config = SettingsConfigDict(env_prefix="APP_")
    port: int = 8000
    debug: bool = False


M_SPECS = collect(M)


@pytest.fixture
def clean_env(monkeypatch):
    for var in ("CI", "PROD"):
        monkeypatch.delenv(var, raising=False)


# =============================================================================================
# Rule 6 - one key-resolution function: env_prefix + alias / field name
# =============================================================================================


def test_prefix_is_uppercased_unless_case_sensitive():
    class C(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="app_")
        port: int = 1

    assert keys(C) == ["APP_PORT"]


def test_case_sensitive_keeps_prefix_and_field_case():
    class C(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="App_", case_sensitive=True)
        port: int = 1

    assert keys(C) == ["App_port"]


def test_alias_ignores_prefix_and_is_uppercased():
    class C(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="APP_")
        url: str = Field("x", validation_alias="db_url")

    assert keys(C) == ["DB_URL"]


def test_alias_case_kept_when_case_sensitive():
    class C(BaseSettings):
        model_config = SettingsConfigDict(case_sensitive=True)
        url: str = Field("x", validation_alias="Db_Url")

    assert keys(C) == ["Db_Url"]


def test_plain_alias_argument_is_honoured():
    class C(BaseSettings):
        url: str = Field("x", alias="my_key")

    assert keys(C) == ["MY_KEY"]


def test_alias_choices_uses_first_choice():
    class C(BaseSettings):
        v: str = Field("x", validation_alias=AliasChoices("first", "second"))

    assert keys(C) == ["FIRST"]


def test_alias_path_is_skipped_with_a_warning(caplog):
    class C(BaseSettings):
        ok: int = 1
        nested: str = Field("x", validation_alias=AliasPath("a", 0))

    with caplog.at_level(logging.WARNING):
        assert keys(C) == ["OK"]
    assert "AliasPath" in caplog.text


def test_fields_keep_declaration_order_and_include_inherited():
    class Base(BaseSettings):
        z: int = 1
        a: int = 2

    class Child(Base):
        m: int = 3

    assert keys(Child) == ["Z", "A", "M"]


def test_classvar_and_private_attrs_are_not_env_vars():
    class C(BaseSettings):
        name: str = "x"
        LIMIT: ClassVar[int] = 3
        _cache: int = 0

    assert keys(C) == ["NAME"]


def test_both_files_use_the_same_keys(tmp_path):
    class C(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="P_")
        a: int = 1
        b: str = Field("x", validation_alias="Bee")
        c: SecretStr = SecretStr("s")

    ex, env = tmp_path / ".env.example", tmp_path / ".env"
    sync_env(C, soft=[env], hard=[ex])
    assert keys_in(r(ex)) == keys_in(r(env)) == set(keys(C)) == {"P_A", "BEE", "P_C"}


def test_env_sync_on_init_flag_is_not_an_env_var(tmp_path, clean_env):
    class B(EnvManagedSettings):
        env_sync_on_init = False
        x: int = 1

    assert keys(B) == ["X"]


# =============================================================================================
# Rule 1 - hard files are tool-owned, fully regenerated, deterministic
# =============================================================================================


class Doc(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APP_")
    port: int = Field(8000, description="HTTP port")
    debug: bool = False
    api_key: SecretStr


Doc.__module__, Doc.__qualname__ = "app.settings", "Settings"

DOC_EXAMPLE = (
    "# Generated by pydantic-env-manager from app.settings.Settings. Do not edit by hand.\n"
    "\n"
    "# APP_PORT (int, default: 8000) - HTTP port\n"
    "APP_PORT=8000\n"
    "\n"
    "# APP_DEBUG (bool, default: false)\n"
    "APP_DEBUG=false\n"
    "\n"
    "# APP_API_KEY (SecretStr, secret, required)\n"
    "APP_API_KEY=\n"
)


def test_hard_file_matches_documented_format_exactly(tmp_path):
    ex = tmp_path / ".env.example"
    sync_env(Doc, soft=[tmp_path / ".env"], hard=[ex])
    assert r(ex) == DOC_EXAMPLE


def test_soft_file_matches_documented_merge_example(tmp_path):
    """docs/usage.md 'What sync produces'. Missing keys follow declaration order (debug, then api_key)."""
    env = w(tmp_path / ".env", "APP_PORT=9000\nLEGACY=1\n")
    sync_env(Doc, soft=[env], hard=[tmp_path / ".env.example"])
    assert r(env) == (
        "APP_PORT=9000\n"
        "\n"
        "APP_DEBUG=false\n"
        "# REQUIRED\n"
        "APP_API_KEY=\n"
        "\n"
        f"{EXTRAS_HEADING}\n"
        "LEGACY=1\n"
    )


def test_hard_output_is_identical_regardless_of_previous_content(tmp_path):
    fresh = tmp_path / "fresh.example"
    stale = w(tmp_path / "stale.example", "# Generated by pydantic-env-manager from old.Thing\nOLD=1\n# hand edit\n")
    sync_env(Doc, soft=[tmp_path / ".env"], hard=[fresh, stale])
    assert r(fresh) == r(stale) == DOC_EXAMPLE


def test_hard_stale_keys_are_dropped_and_new_keys_added(tmp_path):
    class V1(BaseSettings):
        a: int = 1
        b: int = 2

    class V2(BaseSettings):
        a: int = 1
        c: int = 3

    ex = tmp_path / ".env.example"
    sync_env(V1, soft=[tmp_path / ".env"], hard=[ex])
    sync_env(V2, soft=[tmp_path / ".env"], hard=[ex])
    assert keys_in(r(ex)) == {"A", "C"}


def test_hard_runs_are_deterministic_across_folders(tmp_path):
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        sync_env(Doc, soft=[tmp_path / name / ".env"], hard=[tmp_path / name / ".env.example"])
    assert r(tmp_path / "one" / ".env.example") == r(tmp_path / "two" / ".env.example")


def test_hand_edited_hard_file_is_flagged_then_repaired(tmp_path):
    ex = tmp_path / ".env.example"
    env = tmp_path / ".env"
    sync_env(Doc, soft=[env], hard=[ex])
    w(ex, r(ex) + "# sneaky\nINJECTED=1\n")
    assert any("out of date" in p for p in check_env(Doc, soft=[env], hard=[ex]).problems)
    sync_env(Doc, soft=[env], hard=[ex])
    assert r(ex) == DOC_EXAMPLE
    assert check_env(Doc, soft=[env], hard=[ex]).problems == []


@pytest.mark.parametrize("existing", ["", "\n\n  \n"])
def test_empty_or_blank_hard_file_is_adopted(tmp_path, existing):
    ex = w(tmp_path / ".env.example", existing)
    res = sync_env(Doc, soft=[tmp_path / ".env"], hard=[ex])
    assert res.errors == {} and r(ex) == DOC_EXAMPLE


def test_hard_file_with_bom_before_header_is_recognised_as_ours(tmp_path):
    ex = tmp_path / ".env.example"
    ex.write_bytes(b"\xef\xbb\xbf# Generated by pydantic-env-manager from old.X\nOLD=1\n")
    res = sync_env(Doc, soft=[tmp_path / ".env"], hard=[ex])
    assert res.errors == {} and "OLD" not in r(ex)


@pytest.mark.parametrize("content", ["KEEP=1\n", "# my notes\nKEEP=1\n", "x" * 10])
def test_hard_never_overwrites_a_foreign_file(tmp_path, content):
    ex = w(tmp_path / ".env.local", content)
    res = sync_env(Doc, soft=[tmp_path / ".env"], hard=[ex])
    assert ex in res.errors and "not generated" in res.errors[ex]
    assert r(ex) == content
    assert res.files[ex] is False and (tmp_path / ".env").exists()
    assert ex in check_env(Doc, soft=[tmp_path / ".env"], hard=[ex]).errors


def test_hard_crlf_is_kept_and_stays_idempotent(tmp_path):
    ex = tmp_path / ".env.example"
    ex.write_bytes(b"# Generated by pydantic-env-manager from x\r\nOLD=1\r\n")
    sync_env(Doc, soft=[tmp_path / ".env"], hard=[ex])
    data = ex.read_bytes()
    assert data == DOC_EXAMPLE.replace("\n", "\r\n").encode()
    assert sync_env(Doc, soft=[tmp_path / ".env"], hard=[ex]).files[ex] is False
    assert check_env(Doc, soft=[tmp_path / ".env"], hard=[ex]).problems == []


def test_hard_file_never_contains_user_extras_or_soft_content(tmp_path):
    env = w(tmp_path / ".env", "APP_PORT=1234\nLEGACY=keepme\n")
    ex = tmp_path / ".env.example"
    sync_env(Doc, soft=[env], hard=[ex])
    assert "1234" not in r(ex) and "LEGACY" not in r(ex) and EXTRAS_HEADING not in r(ex)


def test_description_is_collapsed_to_one_comment_line(tmp_path):
    class D(BaseSettings):
        a: int = Field(1, description="  spaced   out\n\tINJECTED=1\r\nmore  ")
        b: int = 2

    ex = tmp_path / ".env.example"
    sync_env(D, soft=[tmp_path / ".env"], hard=[ex])
    live = [ln for ln in r(ex).splitlines() if ln and not ln.startswith("#")]
    assert live == ["A=1", "B=2"]
    assert "# A (int, default: 1) - spaced out INJECTED=1 more" in r(ex)


def test_no_description_means_no_dangling_separator(tmp_path):
    ex = tmp_path / ".env.example"
    sync_env(M, soft=[tmp_path / ".env"], hard=[ex])
    assert "# APP_PORT (int, default: 8000)\n" in r(ex)


def test_non_ascii_text_is_written_as_utf8(tmp_path):
    class U(BaseSettings):
        greeting: str = Field("héllo ✓", description="naïve café")

    ex, env = tmp_path / ".env.example", tmp_path / ".env"
    sync_env(U, soft=[env], hard=[ex])
    assert "naïve café" in ex.read_bytes().decode("utf-8")
    assert "héllo ✓" in ex.read_bytes().decode("utf-8") and "héllo ✓" in env.read_bytes().decode("utf-8")
    assert sync_env(U, soft=[env], hard=[ex]).files == {ex: False, env: False}


def test_paths_with_spaces_and_unicode(tmp_path):
    folder = tmp_path / "my project é"
    folder.mkdir()
    res = sync_env(M, soft=[folder / ".env héllo"], hard=[folder / ".env.example"])
    assert res.errors == {} and all(res.files.values())


# =============================================================================================
# Rule 3 - never write secret values
# =============================================================================================


class Secrets(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SEC_")
    a: SecretStr = SecretStr("S3CRET-A")
    b: SecretBytes = SecretBytes(b"S3CRET-B")
    c: Optional[SecretStr] = SecretStr("S3CRET-C")
    d: Union[SecretStr, None] = SecretStr("S3CRET-D")
    e: SecretStr  # required
    f: Optional[SecretStr] = None


@pytest.mark.parametrize("name", ["a", "b", "c", "d", "e", "f"])
def test_every_secret_flavour_is_flagged_and_blank(name):
    spec = {s.key: s for s in collect(Secrets)}[f"SEC_{name.upper()}"]
    assert spec.secret and spec.default == ""


def test_secret_defaults_never_reach_any_output(tmp_path, monkeypatch):
    monkeypatch.setenv("SEC_E", "S3CRET-FROM-OS-ENVIRON")
    ex, env = tmp_path / ".env.example", tmp_path / ".env"
    sync_env(Secrets, soft=[env], hard=[ex])
    for text in (r(ex), r(env)):
        assert "S3CRET" not in text
        for k in "ABCDEF":
            assert f"\nSEC_{k}=\n" in "\n" + text


def test_secret_annotation_has_no_default_clause(tmp_path):
    ex = tmp_path / ".env.example"
    sync_env(Secrets, soft=[tmp_path / ".env"], hard=[ex])
    text = r(ex)
    assert "# SEC_A (SecretStr, secret)\n" in text
    assert "# SEC_E (SecretStr, secret, required)\n" in text


def test_init_kwargs_and_boot_sync_never_leak_secrets(tmp_path, clean_env):
    class B(EnvManagedSettings):
        model_config = SettingsConfigDict(env_file=str(tmp_path / ".env"))
        env_sync_on_init = True
        token: SecretStr = SecretStr("S3CRET-DEFAULT")

    B(token="S3CRET-RUNTIME")
    for p in tmp_path.iterdir():
        assert "S3CRET" not in r(p)


def test_existing_secret_in_soft_file_is_kept_but_never_copied_to_hard(tmp_path):
    env = w(tmp_path / ".env", "SEC_E=my-real-value\n")
    ex = tmp_path / ".env.example"
    sync_env(Secrets, soft=[env], hard=[ex])
    assert "SEC_E=my-real-value\n" in r(env)
    assert "my-real-value" not in r(ex)


# =============================================================================================
# Rule 2 - soft files are user-owned and merge-only
# =============================================================================================

SOFT_CASES = [
    pytest.param("", "APP_PORT=8000\nAPP_DEBUG=false\n", id="empty file gets every key"),
    pytest.param("APP_PORT=1\nAPP_DEBUG=true\n", "APP_PORT=1\nAPP_DEBUG=true\n", id="complete file untouched"),
    pytest.param("# hi\n", "# hi\n\nAPP_PORT=8000\nAPP_DEBUG=false\n", id="comment-only file"),
    pytest.param("\n\n", "APP_PORT=8000\nAPP_DEBUG=false\n", id="blank-only file"),
    pytest.param("  APP_PORT=1\n", "  APP_PORT=1\n\nAPP_DEBUG=false\n", id="indented key recognised"),
    pytest.param("APP_PORT = 1\nAPP_DEBUG = 2\n", "APP_PORT = 1\nAPP_DEBUG = 2\n", id="spaces around ="),
    pytest.param("export APP_PORT=1\nexport APP_DEBUG=0\n", "export APP_PORT=1\nexport APP_DEBUG=0\n", id="export"),
    pytest.param("app_port=1\napp_debug=1\n", "app_port=1\napp_debug=1\n", id="lowercase keys recognised"),
    pytest.param("APP_PORT=\nAPP_DEBUG=\n", "APP_PORT=\nAPP_DEBUG=\n", id="blank values are not 'missing'"),
    pytest.param(
        "# APP_PORT=5\nAPP_DEBUG=1\n",
        "# APP_PORT=5\nAPP_DEBUG=1\n\nAPP_PORT=8000\n",
        id="commented-out key is not a key",
    ),
    pytest.param(
        "APP_PORT\nAPP_DEBUG=1\n",
        "APP_PORT\nAPP_DEBUG=1\n\nAPP_PORT=8000\n",
        id="valueless line kept verbatim, key still missing",
    ),
    pytest.param(
        'APP_PORT="1\nAPP_DEBUG=2"\n',
        'APP_PORT="1\nAPP_DEBUG=2"\n\nAPP_DEBUG=false\n',
        id="key text inside a quoted value is not a key",
    ),
    pytest.param(
        "X='C:\\path\\'\nAPP_PORT=1\nAPP_DEBUG=1\n",
        f"APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nX='C:\\path\\'\n",
        id="single quotes have no escapes",
    ),
    pytest.param(
        'X="C:\\\\"\nAPP_PORT=1\nAPP_DEBUG=1\n',
        f'APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nX="C:\\\\"\n',
        id="escaped backslash before closing double quote",
    ),
    pytest.param(
        'X="say \\"hi\\""\nAPP_PORT=1\nAPP_DEBUG=1\n',
        f'APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nX="say \\"hi\\""\n',
        id="escaped quote inside double quotes",
    ),
    pytest.param(
        "X=it's\nAPP_PORT=1\nAPP_DEBUG=1\n",
        f"APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nX=it's\n",
        id="apostrophe in unquoted value",
    ),
    pytest.param(
        "X= 'a\nb'\nAPP_PORT=1\nAPP_DEBUG=1\n",
        f"APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nX= 'a\nb'\n",
        id="space before multi-line quote",
    ),
    pytest.param(
        "A=1\r\nAPP_PORT=2\nAPP_DEBUG=3\r\n",
        f"APP_PORT=2\nAPP_DEBUG=3\r\n\r\n{EXTRAS_HEADING}\r\nA=1\r\n",
        id="mixed line endings stay byte-for-byte",
    ),
    pytest.param(
        "APP_PORT=1\nAPP_DEBUG=1\nX=1",
        f"APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nX=1\n",
        id="extra on last line without newline",
    ),
    pytest.param("\ufeff", "\ufeffAPP_PORT=8000\nAPP_DEBUG=false\n", id="BOM-only file"),
    pytest.param("APP_PORT=héllo ✓\nAPP_DEBUG=1\n", "APP_PORT=héllo ✓\nAPP_DEBUG=1\n", id="non-ascii value"),
    pytest.param(
        "my.key-1=2\nAPP_PORT=1\nAPP_DEBUG=1\n",
        f"APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nmy.key-1=2\n",
        id="dotted/dashed keys are extras",
    ),
    pytest.param(
        "# about port\nAPP_PORT=1  # inline\n\n\n# about debug\nAPP_DEBUG=0\n",
        "# about port\nAPP_PORT=1  # inline\n\n\n# about debug\nAPP_DEBUG=0\n",
        id="comments, inline comments and blank runs untouched",
    ),
    pytest.param(
        "APP_PORT=1\nAPP_PORT=2\nAPP_DEBUG=1\n", "APP_PORT=1\nAPP_PORT=2\nAPP_DEBUG=1\n", id="duplicates kept"
    ),
]


@pytest.mark.parametrize("text, expected", SOFT_CASES)
def test_soft_merge_table(text, expected):
    assert merge(text, M_SPECS) == expected
    assert merge(expected, M_SPECS) == expected  # and the result is a fixed point


def test_soft_case_sensitive_does_not_match_other_case():
    specs = [s for s in collect(M) if s.key == "APP_PORT"]
    out = merge("app_port=1\n", specs, case_sensitive=True)
    assert out == f"APP_PORT=8000\n\n{EXTRAS_HEADING}\napp_port=1\n"


def test_soft_required_keys_get_marker_and_present_ones_do_not():
    class R(BaseSettings):
        name: str
        other: int = 1

    specs = collect(R)
    assert merge("", specs) == "# REQUIRED\nNAME=\nOTHER=1\n"
    assert merge("NAME=bob\nOTHER=5\n", specs) == "NAME=bob\nOTHER=5\n"
    assert merge("NAME=\nOTHER=5\n", specs) == "NAME=\nOTHER=5\n"  # blank required value is not rewritten


def test_values_are_never_overwritten_even_when_invalid_for_the_type(tmp_path):
    env = w(tmp_path / ".env", "APP_PORT=not-a-number\nAPP_DEBUG=maybe\n")
    sync_env(M, soft=[env], hard=[tmp_path / ".env.example"])
    assert r(env) == "APP_PORT=not-a-number\nAPP_DEBUG=maybe\n"


def test_removed_field_is_never_deleted_from_soft_but_dropped_from_hard(tmp_path):
    class V1(BaseSettings):
        keep: int = 1
        gone: str = "g"

    class V2(BaseSettings):
        keep: int = 1
        fresh: int = 5

    env, ex = tmp_path / ".env", tmp_path / ".env.example"
    sync_env(V1, soft=[env], hard=[ex])
    w(env, r(env).replace("GONE=g", "GONE=my-value"))
    sync_env(V2, soft=[env], hard=[ex])
    assert "GONE=my-value\n" in r(env) and "FRESH=5\n" in r(env) and "KEEP=1\n" in r(env)
    assert r(env).index("FRESH=5") < r(env).index(EXTRAS_HEADING) < r(env).index("GONE=my-value")
    assert "GONE" not in r(ex) and "FRESH" in r(ex)


def test_renamed_field_keeps_old_value_under_extras(tmp_path):
    class Old(BaseSettings):
        old_name: int = 1

    class New(BaseSettings):
        new_name: int = 1

    env = tmp_path / ".env"
    sync_env(Old, soft=[env], hard=[tmp_path / ".env.example"])
    w(env, "OLD_NAME=42\n")
    sync_env(New, soft=[env], hard=[tmp_path / ".env.example"])
    assert r(env) == f"NEW_NAME=1\n\n{EXTRAS_HEADING}\nOLD_NAME=42\n"


def test_extras_are_appended_once_and_new_keys_go_above_the_heading(tmp_path):
    env = w(tmp_path / ".env", "APP_PORT=1\nAPP_DEBUG=1\nMINE=1\n")
    ex = tmp_path / ".env.example"
    sync_env(M, soft=[env], hard=[ex])
    first = r(env)
    assert first == f"APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nMINE=1\n"

    class M2(M):
        extra_flag: bool = True

    sync_env(M2, soft=[env], hard=[ex])
    out = r(env)
    assert out.count(EXTRAS_HEADING) == 1
    assert out.index("APP_EXTRA_FLAG=true") < out.index(EXTRAS_HEADING) < out.index("MINE=1")


def test_user_additions_below_the_extras_heading_stay_in_extras():
    base = f"APP_PORT=1\nAPP_DEBUG=1\n\n{EXTRAS_HEADING}\nA=1\n"
    edited = base + "# note\nB=2\n"
    assert merge(edited, M_SPECS) == edited


def test_promoting_an_extra_to_a_field_leaves_a_single_heading():
    """A key that moved from 'extras' into Settings must not leave a second heading behind."""
    text = f"APP_PORT=1\n\n{EXTRAS_HEADING}\nAPP_DEBUG=1\nOTHER=2\n"
    out = merge(text, M_SPECS)
    assert out.count(EXTRAS_HEADING) == 1
    assert out.index("APP_DEBUG=1") < out.index(EXTRAS_HEADING) < out.index("OTHER=2")
    assert merge(out, M_SPECS) == out


def test_multiline_value_in_extras_moves_intact_with_its_comment():
    text = 'APP_PORT=1\nAPP_DEBUG=1\n# the cert\nCERT="-----BEGIN\nAPP_PORT=999\n-----END"\n'
    out = merge(text, M_SPECS)
    assert out.endswith(f'{EXTRAS_HEADING}\n# the cert\nCERT="-----BEGIN\nAPP_PORT=999\n-----END"\n')
    assert out.count("APP_PORT=") == 2  # the real one + the one inside the certificate


def test_unterminated_quote_is_idempotent_and_loses_nothing():
    text = 'BROKEN="never closed\nAPP_PORT=1\n'
    out = merge(text, M_SPECS)
    assert "BROKEN=\"never closed\nAPP_PORT=1\n" in out
    assert merge(out, M_SPECS) == out


def test_soft_file_bytes_survive_when_nothing_to_add(tmp_path):
    raw = b"# caf\xc3\xa9\r\nAPP_PORT=1\r\n\r\n\r\nAPP_DEBUG=0\r\n"
    env = tmp_path / ".env"
    env.write_bytes(raw)
    res = sync_env(M, soft=[env], hard=[tmp_path / ".env.example"])
    assert env.read_bytes() == raw and res.files[env] is False


def test_crlf_soft_file_gets_crlf_additions(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"APP_PORT=1\r\nMINE=1\r\n")
    sync_env(M, soft=[env], hard=[tmp_path / ".env.example"])
    data = env.read_bytes()
    assert data == f"APP_PORT=1\r\n\r\nAPP_DEBUG=false\r\n\r\n{EXTRAS_HEADING}\r\nMINE=1\r\n".encode()


def test_invalid_utf8_soft_file_is_untouched_and_other_files_still_sync(tmp_path):
    bad = tmp_path / ".env.bad"
    bad.write_bytes(b"APP_PORT=\xff\xfe\n")
    good, ex = tmp_path / ".env", tmp_path / ".env.example"
    res = sync_env(M, soft=[bad, good], hard=[ex])
    assert list(res.errors) == [bad] and bad.read_bytes() == b"APP_PORT=\xff\xfe\n"
    assert res.files == {ex: True, bad: False, good: True}


# --- randomised invariants: never lose a line, never reorder, always converge ----------------

_SAFE_LINES = [
    "APP_PORT=1", "APP_DEBUG=true", "export APP_PORT=2", "app_debug=0", "APP_PORT=", "# comment", "  # indented",
    "", "   ", "garbage line", "=novalue", "# APP_PORT=commented", 'APP_PORT="two words"', "APP_DEBUG='x # y'",
]  # fmt: skip
_EXTRA_LINES = ["X=1", "Y_Z=two words", "# about x", 'Q="a b"', "export W=9", "lower=1", 'ML="a', 'b"']


def _random_text(rng: random.Random, pool: List[str]) -> str:
    lines = [rng.choice(pool) for _ in range(rng.randint(0, 12))]
    eol = rng.choice(["\n", "\r\n"])
    return eol.join(lines) + (eol if lines and rng.random() < 0.8 else "")


@pytest.mark.parametrize("seed", range(80))
def test_fuzz_without_extras_only_appends(seed):
    text = _random_text(random.Random(seed), _SAFE_LINES)
    out = merge(text, M_SPECS)
    lines = text.splitlines(keepends=True)
    while lines and not lines[-1].strip():
        lines.pop()
    base = "".join(lines)
    missing = {s.key for s in M_SPECS} - keys_in(text)
    if not missing:
        assert out == text
    else:
        assert out.startswith(base)  # every original byte kept, in order, nothing inserted in the middle
    assert {s.key for s in M_SPECS} <= keys_in(out)
    assert merge(out, M_SPECS) == out


@pytest.mark.parametrize("seed", range(80))
def test_fuzz_with_extras_loses_nothing_and_converges(seed):
    rng = random.Random(1000 + seed)
    text = _random_text(rng, _SAFE_LINES + _EXTRA_LINES)
    out = merge(text, M_SPECS)
    out_lines = [ln.rstrip("\r\n") for ln in out.splitlines()]
    for ln in text.splitlines():
        if ln.strip():
            assert ln in out_lines, f"lost line {ln!r}"
    assert merge(out, M_SPECS) == out
    assert out.count(EXTRAS_HEADING) <= 1


# =============================================================================================
# Rule 4 - idempotent and atomic
# =============================================================================================


def test_second_run_changes_nothing_on_a_messy_real_world_setup(tmp_path):
    w(tmp_path / ".env", "# mine\nAPP_PORT=1\r\nEXTRA=x\n\n\n")
    kw = dict(hard=[tmp_path / ".env.example", tmp_path / "b.example"], soft=[tmp_path / ".env", tmp_path / ".env.dev"])
    sync_env(Doc, **kw)
    before = snapshot(tmp_path)
    res = sync_env(Doc, **kw)
    assert not any(res.files.values()) and not res.errors
    assert snapshot(tmp_path) == before  # same bytes AND same mtimes: nothing was rewritten


def test_third_run_after_each_kind_of_edit_is_still_stable(tmp_path):
    env, ex = tmp_path / ".env", tmp_path / ".env.example"
    sync_env(Doc, soft=[env], hard=[ex])
    for edit in ("APP_PORT=1\n", "NEW=1\n", "# c\n"):
        w(env, r(env) + edit)
        sync_env(Doc, soft=[env], hard=[ex])
        before = snapshot(tmp_path)
        assert not any(sync_env(Doc, soft=[env], hard=[ex]).files.values())
        assert snapshot(tmp_path) == before


def test_large_settings_class_is_idempotent(tmp_path):
    ns = {f"f{i}": i for i in range(300)}
    big = type("Big", (BaseSettings,), {"__annotations__": {k: int for k in ns}, **ns})
    kw = dict(soft=[tmp_path / ".env"], hard=[tmp_path / ".env.example"])
    sync_env(big, **kw)
    assert not any(sync_env(big, **kw).files.values())
    assert len(keys_in(r(tmp_path / ".env"))) == 300


def test_write_goes_through_same_directory_temp_file_and_rename(tmp_path, monkeypatch):
    import os

    calls = []
    real = os.replace
    def spy(a, b):
        calls.append((Path(a), Path(b)))
        return real(a, b)

    monkeypatch.setattr("pydantic_env_manager.sync.os.replace", spy)
    env, ex = tmp_path / ".env", tmp_path / ".env.example"
    sync_env(M, soft=[env], hard=[ex])
    assert {dst for _, dst in calls} == {env, ex}
    for src, dst in calls:
        assert src.parent == dst.parent and src != dst  # same filesystem => atomic rename


def test_partial_failure_leaves_every_file_whole_and_no_temp_files(tmp_path, monkeypatch):
    import os

    env, ex = w(tmp_path / ".env", "APP_PORT=1\n"), tmp_path / ".env.example"
    real = os.replace

    def flaky(src, dst):
        if Path(dst).name == ".env":
            raise PermissionError("locked")
        return real(src, dst)

    monkeypatch.setattr("pydantic_env_manager.sync.os.replace", flaky)
    res = sync_env(M, soft=[env], hard=[ex])
    assert r(env) == "APP_PORT=1\n"  # failed file is intact
    assert r(ex).startswith("# Generated by pydantic-env-manager")  # unrelated file still synced
    assert list(res.errors) == [env] and res.files == {ex: True, env: False}
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env", ".env.example"]


def test_failure_while_creating_temp_file_is_recorded_not_raised(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("pydantic_env_manager.sync.tempfile.mkstemp", boom)
    res = sync_env(M, soft=[tmp_path / ".env"], hard=[tmp_path / ".env.example"])
    assert len(res.errors) == 2 and list(tmp_path.iterdir()) == []


@POSIX
def test_new_hard_file_is_world_readable_and_new_soft_file_owner_only(tmp_path):
    sync_env(M, soft=[tmp_path / ".env"], hard=[tmp_path / ".env.example"])
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / ".env.example").stat().st_mode & 0o777 == 0o644


@POSIX
def test_existing_file_modes_survive_a_rewrite(tmp_path):
    env, ex = w(tmp_path / ".env", "X=1\n"), w(tmp_path / ".env.example", "# Generated by pydantic-env-manager\n")
    env.chmod(0o640)
    ex.chmod(0o664)
    sync_env(M, soft=[env], hard=[ex])
    assert env.stat().st_mode & 0o777 == 0o640 and ex.stat().st_mode & 0o777 == 0o664


def test_check_env_never_touches_the_filesystem(tmp_path):
    w(tmp_path / ".env", "APP_PORT=1\nSTRAY=1\n")
    w(tmp_path / ".env.example", "# Generated by pydantic-env-manager from x\nSTALE=1\n")
    before = snapshot(tmp_path)
    soft = [tmp_path / ".env", tmp_path / "absent.env"]
    r1 = check_env(M, soft=soft, hard=[tmp_path / ".env.example", tmp_path / "x.ex"])
    assert r1.problems and snapshot(tmp_path) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env", ".env.example"]


# =============================================================================================
# check_env semantics
# =============================================================================================


def test_check_clean_after_sync_and_flags_each_kind_of_drift(tmp_path):
    env, ex = tmp_path / ".env", tmp_path / ".env.example"
    sync_env(Doc, soft=[env], hard=[ex])
    assert check_env(Doc, soft=[env], hard=[ex]) == ([], [], [], {})
    w(env, "APP_PORT=1\n")
    rep = check_env(Doc, soft=[env], hard=[ex])
    assert len(rep.problems) == 1 and rep.missing == ["APP_DEBUG", "APP_API_KEY"]


def test_check_blank_required_value_is_present_not_missing(tmp_path):
    env, ex = tmp_path / ".env", tmp_path / ".env.example"
    sync_env(Doc, soft=[env], hard=[ex])
    assert "APP_API_KEY=\n" in r(env)
    assert check_env(Doc, soft=[env], hard=[ex]).missing == []


def test_check_extras_are_notes_never_problems(tmp_path):
    env, ex = tmp_path / ".env", tmp_path / ".env.example"
    sync_env(M, soft=[env], hard=[ex])
    w(env, r(env) + "ZED=1\nALPHA=1\n")
    rep = check_env(M, soft=[env], hard=[ex])
    assert rep.problems == [] and len(rep.notes) == 1 and "ALPHA, ZED" in rep.notes[0]


def test_check_missing_is_deduplicated_across_soft_files(tmp_path):
    a, b, ex = tmp_path / "a.env", tmp_path / "b.env", tmp_path / ".env.example"
    sync_env(M, soft=[a, b], hard=[ex])
    w(a, "")
    w(b, "")
    rep = check_env(M, soft=[a, b], hard=[ex])
    assert rep.missing == ["APP_PORT", "APP_DEBUG"] and len(rep.problems) == 2


def test_check_absent_soft_is_a_note_absent_hard_is_a_problem(tmp_path):
    rep = check_env(M, soft=[tmp_path / ".env"], hard=[tmp_path / ".env.example"])
    assert any("not found" in n for n in rep.notes)
    assert any("out of date" in p for p in rep.problems)
    assert rep.missing == []


def test_check_reports_unreadable_files_as_errors_not_problems(tmp_path):
    bad = tmp_path / ".env"
    bad.write_bytes(b"\xff\xfe")
    ex = tmp_path / ".env.example"
    sync_env(M, soft=[tmp_path / "ok.env"], hard=[ex])
    rep = check_env(M, soft=[bad, tmp_path / "ok.env"], hard=[ex])
    assert list(rep.errors) == [bad] and rep.problems == []


def test_check_with_empty_settings_class(tmp_path):
    class Empty(BaseSettings):
        pass

    sync_env(Empty, soft=[tmp_path / ".env"], hard=[tmp_path / ".env.example"])
    assert check_env(Empty, soft=[tmp_path / ".env"], hard=[tmp_path / ".env.example"]).problems == []


# =============================================================================================
# Multi-file handling and path arguments
# =============================================================================================


def test_result_shape_and_flag_semantics(tmp_path):
    h1, h2, s1, s2 = (tmp_path / n for n in ("h1", "h2", "s1", "s2"))
    res = sync_env(M, hard=[h1, h2], soft=[s1, s2])
    assert list(res.files) == [h1, h2, s1, s2]  # hard files first, in the order given
    assert res.example_changed and res.env_changed and res.errors == {}
    w(s2, "")
    res = sync_env(M, hard=[h1, h2], soft=[s1, s2])
    assert (res.example_changed, res.env_changed) == (False, True)
    w(h1, "# Generated by pydantic-env-manager\n")
    assert (sync_env(M, hard=[h1, h2], soft=[s1, s2]).example_changed, ) == (True,)


def test_duplicate_paths_are_processed_once(tmp_path):
    ex, env = tmp_path / ".env.example", tmp_path / ".env"
    res = sync_env(M, hard=[ex, tmp_path / "." / ".env.example"], soft=[env, env])
    assert list(res.files) == [ex, env]


def test_aliased_spellings_of_one_path_clash(tmp_path):
    with pytest.raises(ValueError):
        sync_env(M, hard=[tmp_path / ".env"], soft=[tmp_path / "sub" / ".." / ".env"])
    with pytest.raises(ValueError):
        check_env(M, hard=[tmp_path / ".env"], soft=[tmp_path / ".env"])
    assert list(tmp_path.iterdir()) == []


def test_accepts_str_paths_and_single_str_arguments(tmp_path):
    res = sync_env(M, hard=str(tmp_path / "h"), soft=str(tmp_path / "s"))
    assert set(res.files) == {tmp_path / "h", tmp_path / "s"}
    res = sync_env(M, str(tmp_path / "s2"), str(tmp_path / "h2"))
    assert set(res.files) == {tmp_path / "h2", tmp_path / "s2"}


def test_shorthand_and_list_arguments_combine(tmp_path):
    res = sync_env(
        M, env_file=tmp_path / "a", example_file=tmp_path / "b", hard=[tmp_path / "c"], soft=[tmp_path / "d"]
    )
    assert set(res.files) == {tmp_path / n for n in "abcd"}


def test_defaults_are_dot_env_and_dot_env_example_in_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sync_env(M)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env", ".env.example"]


def test_default_hard_file_sits_next_to_first_soft_file(tmp_path):
    (tmp_path / "cfg").mkdir()
    sync_env(M, soft=[tmp_path / "cfg" / ".env", tmp_path / ".env.other"])
    assert (tmp_path / "cfg" / ".env.example").exists() and not (tmp_path / ".env.example").exists()


def test_explicit_soft_overrides_the_class_env_file(tmp_path):
    class C(BaseSettings):
        model_config = SettingsConfigDict(env_file=str(tmp_path / "from_config.env"))
        a: int = 1

    sync_env(C, soft=[tmp_path / "explicit.env"])
    assert (tmp_path / "explicit.env").exists() and not (tmp_path / "from_config.env").exists()


def test_class_env_file_may_be_a_path_object_or_a_tuple_with_blanks(tmp_path):
    class P(BaseSettings):
        model_config = SettingsConfigDict(env_file=tmp_path / "p.env")
        a: int = 1

    class T(BaseSettings):
        model_config = SettingsConfigDict(env_file=(tmp_path / "t1.env", tmp_path / "t2.env"))
        a: int = 1

    sync_env(P)
    sync_env(T)
    assert {p.name for p in tmp_path.iterdir()} >= {"p.env", "t1.env", "t2.env", ".env.example"}


def test_same_file_in_class_config_twice_is_not_a_clash(tmp_path):
    class T(BaseSettings):
        model_config = SettingsConfigDict(env_file=(tmp_path / "a.env", tmp_path / "a.env"))
        a: int = 1

    assert sync_env(T).errors == {}


def test_each_unreachable_path_is_reported_individually(tmp_path, caplog):
    folder = tmp_path / "isdir"
    folder.mkdir()
    ghost = tmp_path / "no" / "such" / ".env"
    ok = tmp_path / ".env"
    with caplog.at_level(logging.WARNING):
        res = sync_env(M, hard=[folder], soft=[ghost, ok])
    assert set(res.errors) == {folder, ghost}
    assert "is a directory" in res.errors[folder] and "does not exist" in res.errors[ghost]
    assert res.files[ok] is True and not (tmp_path / "no").exists()
    assert str(folder) in caplog.text and str(ghost) in caplog.text


def test_created_files_logged_at_info_and_changes_to_existing_files_are_not(tmp_path, caplog):
    env = w(tmp_path / ".env", "")
    with caplog.at_level(logging.INFO):
        sync_env(M, soft=[env], hard=[tmp_path / ".env.example"])
    assert ".env.example" in caplog.text and "created" in caplog.text
    assert f"created {env} (soft)" not in caplog.text


def test_api_exports_and_result_types():
    for name in ("sync_env", "check_env", "EnvManagedSettings", "SyncResult", "CheckReport"):
        assert hasattr(pydantic_env_manager, name)
    assert set(pydantic_env_manager.SyncResult._fields) == {"example_changed", "env_changed", "files", "errors"}
    assert set(pydantic_env_manager.CheckReport._fields) == {"problems", "notes", "missing", "errors"}


# =============================================================================================
# Defaults render so that pydantic-settings reads them back unchanged
# =============================================================================================


class Color(enum.Enum):
    RED = "red"


ROUND_TRIP = [
    pytest.param(int, 8000, id="int"),
    pytest.param(int, -5, id="negative int"),
    pytest.param(float, 1.5, id="float"),
    pytest.param(bool, True, id="bool true"),
    pytest.param(bool, False, id="bool false"),
    pytest.param(List[int], [1, 2, 3], id="list"),
    pytest.param(List[int], [], id="empty list"),
    pytest.param(Dict[str, int], {"a": 1}, id="dict"),
    pytest.param(Color, Color.RED, id="enum"),
    pytest.param(str, "", id="empty str"),
    pytest.param(str, "plain", id="plain"),
    pytest.param(str, "has space", id="space"),
    pytest.param(str, " lead", id="leading space"),
    pytest.param(str, "trail ", id="trailing space"),
    pytest.param(str, "a#b", id="hash"),
    pytest.param(str, "#start", id="starts with hash"),
    pytest.param(str, 'say "hi"', id="double quotes"),
    pytest.param(str, "it's", id="apostrophe"),
    pytest.param(str, "back\\slash", id="backslash"),
    pytest.param(str, "C:\\path\\", id="trailing backslash"),
    pytest.param(str, "two\nlines", id="newline"),
    pytest.param(str, "a=b", id="equals"),
    pytest.param(str, "x\ty", id="tab"),
    pytest.param(str, "$HOME", id="bare dollar"),
    pytest.param(str, "héllo ✓", id="unicode"),
]


@pytest.mark.parametrize("typ, default", ROUND_TRIP)
def test_generated_example_loads_back_to_the_declared_default(tmp_path, monkeypatch, typ, default):
    monkeypatch.delenv("RT_VALUE", raising=False)
    ex = tmp_path / ".env.example"

    class RT(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="RT_", env_file=str(ex), env_file_encoding="utf-8")
        value: typ = default

    sync_env(RT, soft=[tmp_path / ".env"], hard=[ex])
    assert RT().value == default


# =============================================================================================
# Rule 5 - env_sync_on_init never hurts the app
# =============================================================================================


def _boot(tmp_path, **flags):
    class B(EnvManagedSettings):
        model_config = SettingsConfigDict(env_file=str(tmp_path / ".env"))
        env_sync_on_init = flags.get("on", True)
        port: int = 1

    return B


def test_boot_sync_is_idempotent_and_does_not_rewrite(tmp_path, clean_env):
    B = _boot(tmp_path)
    B()
    before = snapshot(tmp_path)
    B()
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("var", ["CI", "PROD"])
@pytest.mark.parametrize("value", ["1", "true", "True", "yes", "anything"])
def test_boot_sync_skipped_for_truthy_values(tmp_path, clean_env, monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    _boot(tmp_path)()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("var", ["CI", "PROD"])
@pytest.mark.parametrize("value", ["", "0", "false", "FALSE", "False"])
def test_boot_sync_runs_for_falsy_values(tmp_path, clean_env, monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    _boot(tmp_path)()
    assert (tmp_path / ".env").exists()


def test_boot_sync_is_opt_in_even_when_ci_is_unset(tmp_path, clean_env):
    _boot(tmp_path, on=False)()
    assert list(tmp_path.iterdir()) == []


def test_boot_sync_flag_is_inherited_by_subclasses(tmp_path, clean_env):
    class Child(_boot(tmp_path)):
        extra: int = 2

    Child()
    assert "EXTRA=2" in r(tmp_path / ".env")


@pytest.mark.parametrize("exc", [RuntimeError("x"), ValueError("clash"), OSError("io"), KeyError("k")])
def test_boot_sync_swallows_any_failure_with_a_warning(tmp_path, clean_env, monkeypatch, caplog, exc):
    def boom(*a, **k):
        raise exc

    monkeypatch.setattr("pydantic_env_manager.sync.sync_env", boom)
    with caplog.at_level(logging.WARNING):
        assert _boot(tmp_path)().port == 1
    assert "sync failed" in caplog.text


def test_boot_sync_with_unwritable_location_still_starts_the_app(tmp_path, clean_env, caplog):
    blocker = w(tmp_path / "file_not_dir", "x")
    with caplog.at_level(logging.WARNING):
        app = _boot(blocker / "inner")().port
    assert app == 1 and caplog.text


def test_invalid_settings_still_raise_their_own_validation_error(tmp_path, clean_env):
    class B(EnvManagedSettings):
        model_config = SettingsConfigDict(env_file=str(tmp_path / ".env"))
        env_sync_on_init = True
        needed: int

    with pytest.raises(Exception) as info:
        B()
    assert "needed" in str(info.value).lower()


# =============================================================================================
# CLI
# =============================================================================================


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Write a settings module in tmp_path, chdir there and return its `module:Class` target."""
    monkeypatch.chdir(tmp_path)
    name = "qa_" + uuid.uuid4().hex
    w(
        tmp_path / f"{name}.py",
        "from pydantic_settings import BaseSettings\n"
        "class Settings(BaseSettings):\n    port: int = 1\n"
        "class Plain:\n    pass\n"
        "settings = Settings()\n"
        "answer = 42\n",
    )
    return name


def test_cli_sync_output_and_exit_codes(cli, tmp_path, capsys):
    assert main(["sync", f"{cli}:Settings"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("updated:") and ".env" in out and ".env.example" in out
    assert main(["sync", f"{cli}:Settings"]) == 0
    assert capsys.readouterr().out.strip() == "already in sync"


def test_cli_check_drift_goes_to_stderr_with_exit_1_and_writes_nothing(cli, tmp_path, capsys):
    assert main(["check", f"{cli}:Settings"]) == 1
    captured = capsys.readouterr()
    assert "drift:" in captured.err and "drift:" not in captured.out
    assert not (tmp_path / ".env").exists() and not (tmp_path / ".env.example").exists()


def test_cli_check_prints_extras_as_notes_on_stdout_and_exits_0(cli, tmp_path, capsys):
    main(["sync", f"{cli}:Settings"])
    w(tmp_path / ".env", r(tmp_path / ".env") + "STRAY=1\n")
    capsys.readouterr()
    assert main(["check", f"{cli}:Settings"]) == 0
    assert "note:" in capsys.readouterr().out


def test_cli_aliases_and_repeatable_flags(cli, tmp_path):
    args = ["--env", "a.env", "--example", "a.example", "--soft", "b.env", "--hard", "b.example"]
    assert main(["sync", f"{cli}:Settings", *args]) == 0
    assert {p.name for p in tmp_path.iterdir()} >= {"a.env", "a.example", "b.env", "b.example"}
    assert not (tmp_path / ".env").exists() and not (tmp_path / ".env.example").exists()


def test_cli_soft_only_puts_default_hard_file_beside_it(cli, tmp_path):
    (tmp_path / "cfg").mkdir()
    assert main(["sync", f"{cli}:Settings", "--soft", "cfg/.env"]) == 0
    assert (tmp_path / "cfg" / ".env.example").exists() and not (tmp_path / ".env.example").exists()


def test_cli_unreachable_path_exits_2_and_other_files_still_sync(cli, tmp_path, capsys):
    assert main(["sync", f"{cli}:Settings", "--soft", "nodir/.env", "--soft", ".env"]) == 2
    assert "nodir" in capsys.readouterr().err
    assert (tmp_path / ".env").exists()


def test_cli_hard_soft_clash_exits_2_and_writes_nothing(cli, tmp_path, capsys):
    def names():
        return {p.name for p in tmp_path.iterdir() if p.name != "__pycache__"}

    before = names()
    assert main(["sync", f"{cli}:Settings", "--hard", "x", "--soft", "x"]) == 2
    assert "both hard and soft" in capsys.readouterr().err
    assert names() == before


def test_cli_check_foreign_hard_file_exits_2(cli, tmp_path, capsys):
    w(tmp_path / ".env.example", "MINE=1\n")
    assert main(["check", f"{cli}:Settings"]) == 2
    assert r(tmp_path / ".env.example") == "MINE=1\n"


@pytest.mark.parametrize(
    "target",
    [
        "nocolon", ":Settings", "mod:", "definitely_missing_module_qa:Settings",
        "{m}:Missing", "{m}:Plain", "{m}:settings", "{m}:answer",
    ],  # fmt: skip
)
def test_cli_rejects_bad_targets_with_a_message(cli, capsys, target):
    with pytest.raises(SystemExit) as info:
        main(["sync", target.format(m=cli)])
    assert info.value.code not in (0, None)


@pytest.mark.parametrize("argv", [[], ["bogus", "m:C"], ["sync"], ["sync", "m:C", "--nope"]])
def test_cli_usage_errors_exit_2(argv):
    with pytest.raises(SystemExit) as info:
        main(argv)
    assert info.value.code == 2


def test_cli_dotted_module_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pkg = "qa_pkg_" + uuid.uuid4().hex
    (tmp_path / pkg).mkdir()
    w(tmp_path / pkg / "__init__.py", "")
    w(
        tmp_path / pkg / "conf.py",
        "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    a: int = 1\n",
    )
    assert main(["sync", f"{pkg}.conf:Settings"]) == 0


# =============================================================================================
# Packaging and project constraints from CLAUDE.md
# =============================================================================================


def test_only_runtime_dependency_is_pydantic_settings():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    deps = re.search(r"^dependencies\s*=\s*\[(.*?)\]", text, re.S | re.M).group(1)
    assert re.findall(r'"([^"]+)"', deps) == ["pydantic-settings>=2"]


def test_console_script_points_at_cli_main():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'pydantic-env-manager = "pydantic_env_manager.cli:main"' in text


def test_version_matches_between_package_and_pyproject():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^version\s*=\s*"([^"]+)"', text, re.M).group(1) == pydantic_env_manager.__version__


@pytest.mark.parametrize("path", sorted(SRC.glob("*.py")), ids=lambda p: p.name)
def test_source_is_python39_compatible(path):
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, feature_version=(3, 9))  # rejects `match` and other 3.10+ syntax
    if path.name != "__init__.py" or "annotation" in source:
        assert "from __future__ import annotations" in source
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            pytest.fail(f"{path.name}:{node.lineno} uses `X | Y` which is not valid at runtime on 3.9")


def test_no_forbidden_runtime_imports():
    banned = {"typer", "click", "yaml", "tomllib", "toml"}
    for path in SRC.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )
            assert not {m.split(".")[0] for m in mods} & banned, f"{path.name} imports a banned module"


def test_no_python_dash_m_entry_point():
    assert not (SRC / "__main__.py").exists()

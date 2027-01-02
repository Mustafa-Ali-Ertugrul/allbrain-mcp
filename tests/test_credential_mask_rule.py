"""Parametrized corpora for the assignment masking rule in security/redaction.py."""

from __future__ import annotations

import time

import pytest

from allbrain.security import redaction
from allbrain.security.redaction import MASK, is_secret_value, mask_assignments, sanitize_payload, sanitize_text

# Mask corpus from the security research probe (all values are invented).
MASK_CASES = [
    "password=HoneyCedar9021",
    'password: "BlueFinch_2027!"',
    "passwd=CabinLamp3908!",
    "api_key=Sample_ApiKey_94M2X",
    "API_KEY=Qz7Pa1Kx4Lm8Vn2Rt5Ws0",
    "AWS_SECRET_ACCESS_KEY=K9p3R8m1V6t2X5c0Q7w4",
    'aws-secret-access-key: "OakHarbor_77"',
    'token: "tok_demo_9H4k2M7p8Q5v"',
    "token=tok_sample_09384FjvPq07",
    "access_token=DemoAccess_8K3m1Q7v",
    "refresh_token: refresh_2027_4J8m2K",
    "client_secret=client_4C8m2K7v9P",
    "secret_key: SecretKey_0Q8r4M2x",
    'private_key="invented_private_key_blob_9921"',
    "x_api_key: XApiKey_0Q8r4M2x9N",
    "auth_token=AuthToken_9N4r2Q8m",
    "X-API-Key: DemoHeaderKey_98vL3x7Q",
    "api-secret: demoApiSecret_7K2v8P1m",
    "DATABASE_PASSWORD=WindowSeat_4682",
    "DB_PASSWD: CopperRiver_5038",
    '"password": "BlueMarble_4190"',
    "aws_access_key_id=DEMOACCESSKEY12345678",
    "passphrase: violet-cabin-2027",
    "secret=MapleHarbor_2904",
    "--password=StageLamp_5038",
    "Authorization: Bearer demoBearer_9k4m2x7p8q1v",
    "https://service.invalid/?token=demo_query_token_8723",
    "https://demo_user:demo_pass@service.invalid/path",
    "+ API_KEY=DemoApiKey_93jK5mPq8",
]

# Keep corpus from the security research probe.
KEEP_CASES = [
    "token = get_token()",
    "password=None",
    "password: str",
    "max_tokens=500",
    "token_count: 12",
    "def token_count(): pass",
    "tokenize(text)",
    '"token": "page-marker"',
    "next_token = response.next_token",
    "token=self.token",
    "token: get_token()",
    "token",
    "The token is refreshed before use.",
    "Password reset is complete.",
    "Please enter your password below.",
    "Password requirements: use a long phrase.",
    "Token is the input to the lexer.",
    "Parola alanı boş bırakılabilir.",
    "Şifre sıfırlama bağlantısının süresi doldu.",
    "Token sayısını artırmayın.",
    "Erişim anahtarı örneği README'de açıklanıyor.",
    "password: str | None = None",
    "settings.password = None",
    'config["token"] = get_token()  # refresh later',
    "max_tokens = 500",
    "token_count: 12",
    "--max-tokens=500",
    "-token_count 12",
    "# .env.example: API_KEY=your_api_key_here",
    "+ DB_PASSWORD=changeme  # .env.example",
    "+ AWS_SECRET_ACCESS_KEY=${AWS_SECRET_ACCESS_KEY}",
    '+ password: "<set-in-your-shell>"',
    "diff --git a/.env.example b/.env.example",
    "--- a/.env.example",
    "+++ b/.env.example",
    "@@ -1,2 +1,2 @@",
    "+MAX_TOKENS=500",
    "-token_count: 8",
    "The password field accepts an environment variable reference.",
    "A token bucket limits requests per second.",
    "E   assert token_count == 12",
    "https://service.invalid/api/search?limit=10&page=2",
    "--token-count=3",
    "Tokenization happens before stemming.",
    "The word password appears in the documentation.",
]

# Hard keep cases from the lead's rule check.
HARD_KEEP_CASES = [
    "password=password",
    "api_key=api_key",
    "connect(user=user, password=user_password)",
    "api_key=settings.api_key",
    "token=token",
    "secret: bool",
    "password: use a long phrase",
    "token: the lexer input",
    "password = request.form['password']",
    "token = tokens[0]",
    "api_key: Optional[str]",
    "`password=` text",
    "password=...",
    "def login(password: str) -> bool",
    "secret = load_secret(path)",
    "token: str = 'x'",
    "access_token: required",
    "the token=value form",
    "password=pass_arg",
    "session_token=ctx.session.token",
]

NEW_MASK_CASES = [
    "password=Hunter2024",
    "postgres password: hunter22!",
    "export GITHUB_TOKEN=abcd1234efgh5678",
    "{'passwd': 'k3yk3yk3y'}",
    "psql password=s3cr3tpw host=db",
    "API_KEY: abcdefghijklmnopqrstuvwxyz",
    "-e DB_PASSWORD=zebra_lamp_77 image",
    "parola/password=Çilek2024!",
]

NEW_KEEP_CASES = [
    "password = getpass.getpass()",
    "PASSWORD_MIN_LENGTH=12",
    "secret_name: my-app-db-secret",
    "token_type: bearer_token_v2",
    "password: UserPasswordField",
    "def f(api_key=DEFAULT_API_KEY):",
    "api_key=args.api_key,",
    "password=user.password)",
    "- token: see docs/auth.md",
    "access_key = row['access_key']",
    "parola: en az 8 karakter",
    "token => value",
    "password==other_password",
    "if token == expected_token_1:",
    "secret := loadSecret1()",
    "tokens = 1234567890123",
    "password:\n  type: string",
    "password=str(row[1])",
    "token=tokens_by_id[12]",
    "passwords=12345678",
]

ORDINARY_CASES = [
    '"password": "cannot be empty"',
    '"password": "must be at least 8 characters"',
    '"token": "expired or invalid"',
    '"secret": "not configured yet"',
    'error(password="invalid input")',
    '"api_key": "set via environment"',
    '"password": "en az sekiz karakter"',
    "API_KEY=MY_ENV_VAR",
    "API_KEY=undefined",
    "PASSWORD=required",
    "TOKEN=optional",
    "max_token=100000",
    "private_key=/home/user/.ssh/id_ed25519",
    "private_key=~/.ssh/id_rsa",
    "password=argon2",
    "password=sha256",
    "token=oauth2",
    "token=page-2",
    'token="page-2"',
    "token=cursor_12",
    "auth_token=v2.0.1",
    "şifre alanı zorunludur",
    "token değeri sayfalama için kullanılır",
    "password: şifre alanı boş olamaz",
    "parola: en az sekiz karakter olmalı",
    "Erişim belirteci yenilenmeden önce doğrulanır.",
]

ADVERSARIAL_SECRETS = [
    "passphrase=correct-horse-battery-staple",
    '"passphrase": "correct-horse-battery-staple"',
    'DB_PASSWORD="correct-horse-battery-staple"',
    'API_KEY="AbCdEfGhIjKlMnOpQrStUvWx"',
    'password="MySuperSecretPassword"',
    'token: "tok_live_AbCdEfGhIjKlMnOpQrSt"',
    r'password="\"RealSecret99"',
    r'password="foo\"RealSecret99"',
    "_API_KEY=Qz7Pa1Kx4Lm8Vn2Rt5Ws0",
    "MY_APP_PROD_EU_WEST_DB_PASSWORD=Secret1234",
    "Authorization: Basic dXNlcjpwYXNzMTIzNA==",
    "Authorization: Token tok_9H4k2M7p8Q5v",
    "password=RiverBank!@#",
    "password=CedarCorp!@#",
    "password=Hunter2024",
    "password=Ab3$k9)mP2",
    "password=YourBank!@#",
    "password=ExampleCorp!@#",
]

DOCUMENTED_LIMITS = [
    "password=SuperSecretAdminPassword",
    "api_key=AbCdEfGhIjKlMnOpQrStUvWx",
    "password=Ab3(k9mP2)",
    "password=Secret9[abc]",
    "password=Kx9,m2!pQ7",
    "DB_PASSWORD=TESTING_PROD_SECRET",
]


@pytest.mark.parametrize("text", MASK_CASES + NEW_MASK_CASES + ADVERSARIAL_SECRETS)
def test_sanitize_text_masks_assignment_secrets(text: str) -> None:
    assert sanitize_text(text) != text


@pytest.mark.parametrize("text", KEEP_CASES + HARD_KEEP_CASES + NEW_KEEP_CASES + ORDINARY_CASES)
def test_sanitize_text_keeps_ordinary_and_code_text(text: str) -> None:
    assert sanitize_text(text) == text


@pytest.mark.parametrize("text", DOCUMENTED_LIMITS)
def test_documented_word_only_and_bracketed_limits_stay_unchanged(text: str) -> None:
    assert mask_assignments(text) == text


def test_authorization_schemes_other_than_bearer_are_masked() -> None:
    for header in (
        "Authorization: Basic dXNlcjpwYXNzMTIzNA==",
        "Authorization: Token tok_9H4k2M7p8Q5v",
        "Authorization: ApiKey invented_header_value_91",
    ):
        assert MASK in sanitize_text(header)
        assert "invented_header_value_91" not in sanitize_text(header)
        assert "dXNlcjpwYXNzMTIzNA==" not in sanitize_text(header)
        assert "tok_9H4k2M7p8Q5v" not in sanitize_text(header)


def test_masking_is_idempotent() -> None:
    for text in MASK_CASES + NEW_MASK_CASES + ADVERSARIAL_SECRETS:
        once = sanitize_text(text)
        assert sanitize_text(once) == once
    payload = {
        "note": "password=Hunter2024",
        "token": "tok_sample_09384FjvPq07",
        "page_token": "page-marker",
        "nested": [{"text": "Authorization: Basic dXNlcjpwYXNzMTIzNA=="}],
    }
    once_payload = sanitize_payload(payload)
    assert sanitize_payload(once_payload) == once_payload


def test_dict_token_passwd_and_passphrase_policy() -> None:
    result = sanitize_payload(
        {
            "token": "invented_token_value_91",
            "passwd": "invented_pass_91",
            "passphrase": "invented phrase 91",
            "page_token": "page-marker",
            "next_token": "next-page-2",
            "db_passwd": "invented_pass_92",
        }
    )
    assert result["token"] == MASK
    assert result["passwd"] == MASK
    assert result["passphrase"] == MASK
    assert result["db_passwd"] == MASK
    assert result["page_token"] == "page-marker"
    assert result["next_token"] == "next-page-2"
    assert is_secret_value("token", "invented_token_value_91", quoted=True)
    assert not is_secret_value("token", "page-marker", quoted=True)


def test_mask_rule_scales_on_large_inputs() -> None:
    corpus = ("ordinary English and Turkish prose; max_tokens=500; token_count: 12\n" * 16_000)[: 1024 * 1024]
    started = time.process_time()  # processor time: other tests run at the same moment
    assert sanitize_text(corpus) == corpus
    for stress in ("a_" * 524_288, "password=" * 116_508, 'password="' + "\\" * 1_048_576):
        assert sanitize_text(stress)
    assert time.process_time() - started < 5.0


_HOSTILE_BY_CHAIN = {
    "anthropic": "sk-ant-" + "a" * 200_000,
    "openai": "sk-" + "a" * 200_000,
    "openai_project": "sk-proj-" + "a" * 200_000,
    "github_pat": "ghp_" + "a" * 200_000,
    "github_oauth": "gho_" + "a" * 200_000,
    "github_user": "ghu_" + "a" * 200_000,
    "github_refresh": "ghr_" + "a" * 200_000,
    "github_server_to_server": "ghs_" + "a" * 200_000,
    "github_pat_fine_grained": "github_pat_" + "a" * 200_000,
    "gitlab_pat": "glpat-" + "a" * 200_000,
    "aws_access_key": "AKIA" + "A" * 200_000,
    "slack_token": "xoxb-" + "a" * 200_000,
    "jwt": "eyJ" + "a." * 100_000,
    "ssh_private_key": "-----BEGIN PRIVATE KEY-----" + "A" * 200_000,
    "stripe": "sk_live_" + "a" * 200_000,
    "stripe_webhook": "whsec_" + "a" * 200_000,
    "twilio": "AC" + "a" * 200_000,
    "google_api_key": "AIza" + "a" * 200_000,
    "bearer_token": "authorization: bearer " + "a" * 200_000,
    "authorization_header": "authorization: basic " + "a" * 200_000,
}

_HOSTILE_TEXTS = [
    "a" * 200_000,
    "a_" * 100_000,
    '"' * 200_000,
    "'" * 200_000,
    "\\" * 200_000,
    "password=" * 25_000,
    'password="' + "\\" * 200_000,
    "?token=" * 33_333,
    "http://" + "a" * 200_000 + "@",
    "-----BEGIN PRIVATE KEY-----" * 7_500,
    "eyJ" * 67_000,
    "bearer " * 33_000,
    "Authorization: " * 15_000,
    "sk-ant-" * 33_000,
]


def test_each_credential_pattern_is_fast_on_hostile_200kb_text() -> None:
    for pattern, secret_type in redaction.SECRET_PATTERNS:
        texts = [_HOSTILE_BY_CHAIN.get(secret_type, "a" * 200_000), _HOSTILE_TEXTS[0], _HOSTILE_TEXTS[5]]
        for text in texts:
            assert len(text) >= 200_000
            started = time.process_time()
            pattern.search(text)
            elapsed = time.process_time() - started
            assert elapsed < 0.5, f"{secret_type} took {elapsed:.3f}s on 200 KB"
    for name, compiled in (
        ("assignment", redaction._ASSIGNMENT_RE),
        ("query", redaction._QUERY_PAIR_RE),
        ("userinfo", redaction._EMBEDDED_URL_USERINFO_RE),
    ):
        for text in [*_HOSTILE_TEXTS, *_HOSTILE_BY_CHAIN.values()]:
            assert len(text) >= 200_000
            started = time.process_time()
            compiled.search(text)
            elapsed = time.process_time() - started
            assert elapsed < 0.5, f"{name} took {elapsed:.3f}s on 200 KB"

from copy import deepcopy
from logging import INFO

from allbrain.security.redaction import sanitize_payload
from tests._helpers import make_openai_key


def test_openai_key_masked() -> None:
    result = sanitize_payload({"key": make_openai_key()})
    assert result["key"] == "********"


def test_anthropic_key_masked() -> None:
    result = sanitize_payload({"key": "sk-ant-" + "a" * 36})
    assert result["key"] == "********"


def test_anthropic_key_classified_as_anthropic(caplog) -> None:
    caplog.set_level(INFO)
    sanitize_payload({"token": "sk-ant-" + "a" * 36})

    records = [record for record in caplog.records if record.message == "secret_redacted"]
    assert records
    assert "anthropic" in records[-1].types
    assert "openai" not in records[-1].types


def test_github_pat_masked() -> None:
    result = sanitize_payload({"key": "ghp_" + "a" * 36})
    assert result["key"] == "********"


def test_github_oauth_masked() -> None:
    result = sanitize_payload({"key": "gho_" + "a" * 36})
    assert result["key"] == "********"


def test_github_user_token_masked() -> None:
    result = sanitize_payload({"key": "ghu_" + "a" * 36})
    assert result["key"] == "********"


def test_github_refresh_token_masked() -> None:
    result = sanitize_payload({"key": "ghr_" + "a" * 36})
    assert result["key"] == "********"


def test_aws_access_key_masked() -> None:
    result = sanitize_payload({"key": "AKIA" + "A" * 16})
    assert result["key"] == "********"


def test_slack_bot_token_masked() -> None:
    result = sanitize_payload({"key": "xoxb-" + "a" * 20})
    assert result["key"] == "********"


def test_nested_dict_secrets_masked() -> None:
    result = sanitize_payload({"outer": {"inner": make_openai_key()}})
    assert result["outer"]["inner"] == "********"


def test_list_of_secrets_all_masked() -> None:
    result = sanitize_payload({"tokens": [make_openai_key(), "ghp_" + "b" * 36]})
    assert result["tokens"] == ["********", "********"]


def test_partial_secret_in_string() -> None:
    result = sanitize_payload({"text": "token=" + make_openai_key()})
    assert "token=" in result["text"]
    assert "sk-" not in result["text"]
    assert result["text"] == "token=********"


def test_multiple_secrets_in_one_string() -> None:
    key_a = make_openai_key()
    key_b = "ghp_" + "b" * 36
    result = sanitize_payload({"text": f"{key_a} {key_b}"})
    assert result["text"] == "******** ********"


def test_github_server_token_masked() -> None:
    result = sanitize_payload({"key": "ghs_" + "a" * 36})
    assert result["key"] == "********"


def test_jwt_masked() -> None:
    result = sanitize_payload({"token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dQw4w9WgXcQ"})
    assert result["token"] == "********"


def test_ssh_private_key_masked() -> None:
    key = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
    result = sanitize_payload({"key": key})
    assert result["key"] == "********"


def test_stripe_live_key_masked() -> None:
    result = sanitize_payload({"key": "sk_live_" + "a" * 24})
    assert result["key"] == "********"


def test_stripe_test_key_masked() -> None:
    result = sanitize_payload({"key": "rk_test_" + "a" * 24})
    assert result["key"] == "********"


def test_twilio_sid_masked() -> None:
    result = sanitize_payload({"sid": "AC" + "a" * 30 + "12"})
    assert result["sid"] == "********"


def test_google_api_key_masked() -> None:
    result = sanitize_payload({"key": "AIzaSyD" + "a" * 32})
    assert result["key"] == "********"


def test_bearer_field_masked() -> None:
    result = sanitize_payload({"bearer": "sk-abc123"})
    assert result["bearer"] == "********"


def test_client_secret_field_masked() -> None:
    result = sanitize_payload({"client_secret": "rk_test_xyz"})
    assert result["client_secret"] == "********"


def test_authorization_field_masked() -> None:
    result = sanitize_payload({"authorization": "Bearer mytoken"})
    assert result["authorization"] == "********"


def test_apikey_field_masked() -> None:
    result = sanitize_payload({"apikey": "AIzaSy..."})
    assert result["apikey"] == "********"


def test_safe_string_unchanged() -> None:
    result = sanitize_payload({"msg": "hello world"})
    assert result["msg"] == "hello world"


def test_non_string_passthrough() -> None:
    payload = {"count": 42, "ratio": 0.5, "flag": True, "nothing": None}
    result = sanitize_payload(payload)
    assert result == payload


def test_original_payload_not_mutated() -> None:
    original = {"key": make_openai_key()}
    expected = deepcopy(original)
    sanitize_payload(original)
    assert original == expected, "sanitize_payload mutated the input in-place"


def test_sanitize_valerr_msg_strips_input_value_with_commas() -> None:
    from allbrain.security.redaction import sanitize_valerr_msg

    # input_value containing comma and bracket chars
    msg = (
        "1 validation error for TestModel\n"
        "field\n"
        "  Input should be a valid string "
        "[type=string_type, input_value='a,]secret', input_type=str]"
    )
    cleaned = sanitize_valerr_msg(msg)
    assert "input_value=" not in cleaned
    assert "a,]secret" not in cleaned


def test_sanitize_valerr_msg_preserves_type_and_input_type() -> None:
    from allbrain.security.redaction import sanitize_valerr_msg

    msg = "[type=string_type, input_value='sk-abc', input_type=str]"
    cleaned = sanitize_valerr_msg(msg)
    assert "type=string_type" in cleaned
    assert "input_type=str" in cleaned
    assert "input_value=" not in cleaned


def test_log_does_not_leak_secret(caplog) -> None:
    import logging

    caplog.set_level(INFO)
    logger = logging.getLogger("allbrain.security.redaction")
    # verify the logger exists and capture doesn't throw
    _ = logger

    key = make_openai_key()
    payload = {"key": key}
    sanitize_payload(payload)

    log_text = caplog.text
    assert key not in log_text
    assert "secret_redacted" in log_text


def test_header_x_api_key_masked() -> None:
    result = sanitize_payload({"headers": {"X-Api-Key": "secretvalue"}})
    assert result["headers"]["X-Api-Key"] == "********"


def test_hyphenated_api_key_field_masked() -> None:
    result = sanitize_payload({"api-key": "v"})
    assert result["api-key"] == "********"


def test_nested_password_suffix_masked() -> None:
    result = sanitize_payload({"nested": {"my_password": "p"}})
    assert result["nested"]["my_password"] == "********"


def test_url_query_sensitive_params_masked() -> None:
    url = "https://example.com/callback?api_key=plainsecret&token=abc&safe=1"
    result = sanitize_payload({"url": url})
    assert "plainsecret" not in result["url"]
    assert "token=********" in result["url"]
    assert "safe=1" in result["url"]


def test_url_openai_key_in_query_still_masked() -> None:
    secret = make_openai_key()
    result = sanitize_payload({"url": f"https://x.com?q={secret}"})
    assert secret not in result["url"]
    assert "********" in result["url"]


def test_fp_task_key_not_masked() -> None:
    result = sanitize_payload({"task_key": "task-123", "foreign_key": "fk-9", "metric_key": "m1"})
    assert result["task_key"] == "task-123"
    assert result["foreign_key"] == "fk-9"
    assert result["metric_key"] == "m1"


def test_sanitize_text_url_query() -> None:
    from allbrain.security.redaction import sanitize_text

    text = "failed request https://api.example.com?token=supersecret&ok=1"
    cleaned = sanitize_text(text)
    assert "supersecret" not in cleaned


def test_sanitize_valerr_msg_masks_residual_secret_pattern() -> None:
    from allbrain.security.redaction import sanitize_valerr_msg

    secret = make_openai_key(length=48)
    msg = f"boom detail without input_value but has {secret}"
    cleaned = sanitize_valerr_msg(msg)
    assert secret not in cleaned


def test_github_pat_fine_grained_masked() -> None:
    result = sanitize_payload({"note": "github_pat_" + "a" * 60})
    assert result["note"] == "********"


def test_github_pat_fine_grained_classified(caplog) -> None:
    caplog.set_level(INFO)
    sanitize_payload({"note": "github_pat_" + "a" * 60})

    records = [record for record in caplog.records if record.message == "secret_redacted"]
    assert records
    assert "github_pat_fine_grained" in records[-1].types


def test_glpat_gitlab_pat_masked() -> None:
    result = sanitize_payload({"note": "glpat-" + "A" * 40})
    assert result["note"] == "********"


def test_glpat_gitlab_pat_classified(caplog) -> None:
    caplog.set_level(INFO)
    sanitize_payload({"note": "glpat-" + "A" * 40})

    records = [record for record in caplog.records if record.message == "secret_redacted"]
    assert records
    assert "gitlab_pat" in records[-1].types


def test_raw_bearer_token_masked_in_text() -> None:
    from allbrain.security.redaction import sanitize_text

    cleaned = sanitize_text("Authorization: Bearer hFj9s2kL8mN3pQ7r")
    assert "hFj9s2kL8mN3pQ7r" not in cleaned
    assert "********" in cleaned


def test_raw_bearer_token_masked_in_payload() -> None:
    result = sanitize_payload({"log": "Authorization: Bearer hFj9s2kL8mN3pQ7r"})
    assert "hFj9s2kL8mN3pQ7r" not in result["log"]
    assert "********" in result["log"]


def test_raw_bearer_token_case_insensitive() -> None:
    from allbrain.security.redaction import sanitize_text

    cleaned = sanitize_text("bearer Hfj9S2kL8mN3pQ7r")
    assert "Hfj9S2kL8mN3pQ7r" not in cleaned
    assert "********" in cleaned


def test_raw_bearer_token_classified(caplog) -> None:
    from allbrain.security.redaction import sanitize_text

    caplog.set_level(INFO)
    sanitize_text("Authorization: Bearer hFj9s2kL8mN3pQ7r")

    records = [record for record in caplog.records if record.message == "secret_redacted"]
    assert records
    assert "bearer_token" in records[-1].types


def test_short_bearer_token_not_masked() -> None:
    from allbrain.security.redaction import sanitize_text

    cleaned = sanitize_text("bearer tok")
    assert cleaned == "bearer tok"


def test_plain_bearer_word_not_masked() -> None:
    from allbrain.security.redaction import sanitize_text

    cleaned = sanitize_text("the bearer of the letter arrived")
    assert cleaned == "the bearer of the letter arrived"


# --------------------------------------------------------------------------- #
# Generic secret claim: honest limitation documentation
# --------------------------------------------------------------------------- #


def test_generic_key_value_not_redacted_without_secret_pattern() -> None:
    """Generic keys (e.g. "key") only redact values matching a known secret pattern.

    A generic key=value pair whose value does not match any secret pattern is
    NOT redacted. This is an honest, documented limitation: generic key=value
    redaction is value-pattern dependent, not key-name dependent.
    """
    result = sanitize_payload({"key": "plain-non-secret-value"})
    assert result["key"] == "plain-non-secret-value"


def test_generic_key_value_redacted_when_value_matches_secret_pattern() -> None:
    """Generic keys redact values that match a known secret pattern."""
    result = sanitize_payload({"key": make_openai_key()})
    assert result["key"] == "********"


def test_generic_query_param_not_redacted_without_secret_pattern() -> None:
    """Generic query params (non-sensitive names) only redact values matching a secret pattern."""
    result = sanitize_payload({"url": "https://example.com/callback?foo=plainvalue&safe=1"})
    assert "plainvalue" in result["url"]
    assert "safe=1" in result["url"]


def test_generic_query_param_redacted_when_value_matches_secret_pattern() -> None:
    secret = make_openai_key()
    result = sanitize_payload({"url": f"https://example.com/callback?foo={secret}"})
    assert secret not in result["url"]
    assert "********" in result["url"]

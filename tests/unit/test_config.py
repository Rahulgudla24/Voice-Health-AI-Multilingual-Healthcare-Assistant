import pytest

from config import Config, ConfigError


def test_refuses_to_start_without_keys_in_production():
    cfg = Config.from_env({}, load_env_file=False)
    with pytest.raises(ConfigError) as exc:
        cfg.validate()
    assert "SECRET_KEY" in str(exc.value) and "ENCRYPTION_KEY" in str(exc.value)


def test_production_with_keys_ok():
    from modules.security import Crypto
    cfg = Config.from_env({"SECRET_KEY": "x" * 32, "ENCRYPTION_KEY": Crypto.generate_key()}, load_env_file=False)
    assert cfg.validate() is cfg


def test_testing_mode_generates_ephemeral_keys():
    cfg = Config.from_env({"APP_TESTING": "1"}, load_env_file=False).validate()
    assert cfg.secret_key and cfg.encryption_key


def test_mock_asr_forbidden_in_production():
    from modules.security import Crypto
    cfg = Config.from_env({"SECRET_KEY": "k", "ENCRYPTION_KEY": Crypto.generate_key(), "ASR_ENGINE": "mock"}, load_env_file=False)
    with pytest.raises(ConfigError):
        cfg.validate()


def test_defaults_match_spec():
    cfg = Config.from_env({}, load_env_file=False)
    assert cfg.whisper_model == "small"
    assert cfg.max_upload_mb == 10
    assert cfg.max_followup_turns == 6
    assert cfg.llm_enabled is False  # no key -> LLM disabled


def test_llm_enabled_only_with_key():
    assert Config.from_env({"GEMINI_API_KEY": "abc"}, load_env_file=False).llm_enabled is True
    assert Config.from_env({"GEMINI_API_KEY": "abc", "LLM_ENABLED": "0"}, load_env_file=False).llm_enabled is False


def test_bad_integer_is_reported():
    with pytest.raises(ConfigError):
        Config.from_env({"MAX_UPLOAD_MB": "ten"}, load_env_file=False)


def test_unknown_override_rejected():
    with pytest.raises(ConfigError):
        Config.from_env({}, load_env_file=False).with_overrides({"nope": 1})


def test_login_is_required_by_default_when_configured_from_the_environment():
    from config import Config
    assert Config.from_env({}, load_env_file=False).require_login is True            # production default: nobody starts without an account
    assert Config.from_env({"REQUIRE_LOGIN": "0"}, load_env_file=False).require_login is False
    assert Config.from_env({"RATE_LIMIT_AUTH": "3/minute"}, load_env_file=False).rate_limit_auth == "3/minute"


def test_stt_default_and_langid_settings():
    import pytest
    from config import Config, ConfigError
    c = Config.from_env({"STT_DEFAULT": " Browser ", "ASR_LANGID": "1"}, load_env_file=False)
    assert c.stt_default == "browser" and c.asr_langid is True
    assert Config.from_env({}, load_env_file=False).stt_default == "auto" and Config.from_env({}, load_env_file=False).asr_langid is False
    with pytest.raises(ConfigError):
        Config(testing=True, stt_default="cloud").validate()

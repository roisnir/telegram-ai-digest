import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import pytest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from pytz import UTC, timezone

from digest_nav import refresh_nav
from digest import (
    Config,
    ConfigError,
    load_config,
    DigestParseError,
    normalize_digest,
    time_of_day_label,
    format_telegram_message,
    format_whatsapp_message,
    send_whatsapp,
    build_html_page,
    build_channel_sources,
    compute_channel_stats,
    compute_coverage,
    classify_ad_messages,
    _channel_of_link,
    extract_media_info,
    extract_external_links,
    fetch_messages,
    create_digest,
    main,
    DIGEST_TOOL,
    check_digest_health,
    attach_textless_posts,
    LOCAL_TZ,
)
from alerts import (
    AlertContext,
    alert_failed,
    alert_no_messages,
    alert_unhealthy,
    alert_delivery_failed,
    send_alert,
    format_window,
    format_failure_alert,
    format_health_alert,
)
from telegram_sender import (
    BotSender,
    InMemorySender,
    _coerce_chat_id,
)


REPO_ROOT = Path(__file__).resolve().parent

REQUIRED_ENV = {
    'API_ID': '12345',
    'API_HASH': 'testhash',
    'PHONE_NUMBER': '+1234567890',
    'CHANNEL_USERNAMES': 'testchannel',
    'CLAUDE_API_KEY': 'test-key',
    'TARGET_CHANNEL': '-1001234567890',
    'HTML_OUTPUT_DIR': '/tmp/test-digests',
    'PUBLIC_BASE_URL': 'https://example.com/digest',
    'BOT_TOKEN': 'test-token',
}


def make_config(**overrides) -> Config:
    base = dict(
        api_id=12345,
        api_hash='testhash',
        phone_number='+1234567890',
        channel_usernames=('testchannel',),
        claude_api_key='test-key',
        target_channel='-1001234567890',
        html_output_dir='/tmp/test-digests',
        public_base_url='https://example.com/digest',
        bot_token='test-token',
    )
    return Config(**{**base, **overrides})


@pytest.fixture(autouse=True)
def _never_read_a_real_config():
    """main() loads config. Every test gets a fixed one, so no .env or shell variable can leak in."""
    with patch('digest.load_config', return_value=make_config()):
        yield


@pytest.fixture(autouse=True)
def bot():
    """main() sends through this instead of a real BotSender, so no test can reach Telegram."""
    sender = InMemorySender()
    with patch('digest.BotSender', return_value=sender):
        yield sender


# ---------------------------------------------------------------------------
# Minimal stub classes that mimic Telethon entity types by name
# ---------------------------------------------------------------------------

class MessageEntityUrl:
    def __init__(self, offset, length):
        self.offset = offset
        self.length = length


class MessageEntityTextUrl:
    def __init__(self, offset, length, url):
        self.offset = offset
        self.length = length
        self.url = url

# 07:00 Israel = 04:00 UTC in summer (UTC+3), 05:00 UTC in winter (UTC+2)
# Use aware datetimes in Israel timezone directly to avoid DST ambiguity in tests.
MORNING_IL = datetime(2026, 5, 13, 7, 0, tzinfo=LOCAL_TZ)
EVENING_IL = datetime(2026, 5, 13, 19, 0, tzinfo=LOCAL_TZ)


# ---------------------------------------------------------------------------
# normalize_digest
# ---------------------------------------------------------------------------

class TestNormalizeDigest:
    def test_proper_list_of_dicts_unchanged(self):
        data = {
            "date_range": "...",
            "big_news": [{"headline": "h", "section": "conflict", "links": ["https://t.me/x/1"]}],
            "minor_news": [{"headline": "m", "section": "world", "links": ["https://t.me/x/2"]}],
        }
        result = normalize_digest(data)
        assert result["big_news"][0]["links"] == ["https://t.me/x/1"]
        assert result["minor_news"][0]["links"] == ["https://t.me/x/2"]

    def test_json_string_array_is_parsed(self):
        data = {
            "date_range": "...",
            "big_news": '[{"headline": "h", "section": "conflict", "links": ["https://t.me/x/1"]}]',
            "minor_news": "[]",
        }
        result = normalize_digest(data)
        assert result["big_news"][0]["headline"] == "h"
        assert result["minor_news"] == []

    def test_bare_link_string_promoted_to_links_list(self):
        data = {
            "date_range": "...",
            "big_news": [{"headline": "h", "link": "https://t.me/x/1"}],
            "minor_news": [],
        }
        result = normalize_digest(data)
        assert result["big_news"][0]["links"] == ["https://t.me/x/1"]
        assert "link" not in result["big_news"][0]

    def test_links_as_string_promoted_to_list(self):
        data = {
            "date_range": "...",
            "big_news": [{"headline": "h", "links": "https://t.me/x/1"}],
            "minor_news": [],
        }
        result = normalize_digest(data)
        assert result["big_news"][0]["links"] == ["https://t.me/x/1"]

    def test_non_dict_items_are_filtered_out(self):
        data = {
            "date_range": "...",
            "big_news": [{"headline": "good", "links": []}, "bad string", 42, None],
            "minor_news": [],
        }
        result = normalize_digest(data)
        assert len(result["big_news"]) == 1
        assert result["big_news"][0]["headline"] == "good"

    def test_invalid_json_string_raises_instead_of_dropping_section(self):
        """Regression for the 2026-08-28 incident: an unparseable array field used
        to become [], gutting the digest, which was then published silently."""
        data = {"date_range": "...", "big_news": "not valid json {{{", "minor_news": []}
        with pytest.raises(DigestParseError):
            normalize_digest(data)

    def test_parse_error_names_the_field_and_shows_the_value(self):
        data = {"date_range": "...", "big_news": "not valid json {{{", "minor_news": []}
        with pytest.raises(DigestParseError) as exc:
            normalize_digest(data)
        assert "big_news" in str(exc.value)
        assert "not valid json" in str(exc.value)

    def test_parse_error_truncates_a_huge_offending_value(self):
        data = {"date_range": "...", "big_news": "x" * 5000, "minor_news": []}
        with pytest.raises(DigestParseError) as exc:
            normalize_digest(data)
        message = str(exc.value)
        assert len(message) < 1000
        assert "5000 chars total" in message

    def test_unparseable_minor_news_also_raises(self):
        data = {"date_range": "...", "big_news": [], "minor_news": "{oops"}
        with pytest.raises(DigestParseError) as exc:
            normalize_digest(data)
        assert "minor_news" in str(exc.value)

    def test_non_list_json_string_raises(self):
        """Valid JSON that isn't an array is just as unusable as invalid JSON."""
        data = {"date_range": "...", "big_news": '{"headline": "h"}', "minor_news": []}
        with pytest.raises(DigestParseError) as exc:
            normalize_digest(data)
        assert "big_news" in str(exc.value)

    def test_parse_error_logged_at_error_level(self, caplog):
        data = {"date_range": "...", "big_news": "not valid json {{{", "minor_news": []}
        with caplog.at_level(logging.ERROR):
            with pytest.raises(DigestParseError):
                normalize_digest(data)
        assert any(r.levelno == logging.ERROR and "big_news" in r.getMessage() for r in caplog.records)

    def test_missing_keys_default_to_empty_list(self):
        result = normalize_digest({"date_range": "..."})
        assert result["big_news"] == []
        assert result["minor_news"] == []

    def test_mutates_and_returns_same_dict(self):
        data = {"date_range": "...", "big_news": [], "minor_news": []}
        result = normalize_digest(data)
        assert result is data


# ---------------------------------------------------------------------------
# time_of_day_label
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Strict tool use: the schema must stay inside the grammar-constrained subset
# ---------------------------------------------------------------------------

class TestDigestToolStrictSchema:
    """Guards the `strict: True` contract on DIGEST_TOOL.

    Strict tool use compiles input_schema into a sampling grammar, which is what
    makes a stringified `big_news` structurally impossible (the 2026-08-28 and
    2026-09-11 incidents). The API rejects a schema outside the supported
    subset, so a well-meaning schema edit would break every run at request time
    rather than in review. These tests fail instead.
    """

    # Keywords the strict subset does not accept.
    UNSUPPORTED = {
        "maxItems", "minLength", "maxLength", "pattern", "format", "oneOf",
        "allOf", "anyOf", "not", "$ref", "$defs", "multipleOf", "minimum",
        "maximum", "exclusiveMinimum", "exclusiveMaximum", "uniqueItems",
        "patternProperties", "propertyNames", "const", "if", "then", "else",
    }

    @staticmethod
    def _objects(node, path="root"):
        """Yield (path, node) for every object-typed node in the schema."""
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield path, node
            for key, value in node.get("properties", {}).items():
                yield from TestDigestToolStrictSchema._objects(value, f"{path}.{key}")
            if "items" in node:
                yield from TestDigestToolStrictSchema._objects(node["items"], f"{path}[]")

    @staticmethod
    def _keywords(node):
        seen = set()
        if isinstance(node, dict):
            seen |= set(node.keys())
            for value in node.values():
                seen |= TestDigestToolStrictSchema._keywords(value)
        elif isinstance(node, list):
            for value in node:
                seen |= TestDigestToolStrictSchema._keywords(value)
        return seen

    def test_strict_flag_is_set(self):
        assert DIGEST_TOOL.get("strict") is True

    def test_every_object_forbids_additional_properties(self):
        objects = dict(self._objects(DIGEST_TOOL["input_schema"]))
        assert objects, "expected at least the root object"
        offenders = [p for p, n in objects.items() if n.get("additionalProperties") is not False]
        assert not offenders, f"additionalProperties must be False on: {offenders}"

    def test_root_and_both_item_objects_are_covered(self):
        assert set(dict(self._objects(DIGEST_TOOL["input_schema"]))) == {
            "root", "root.big_news[]", "root.minor_news[]",
        }

    def test_every_object_property_is_required(self):
        """Optional properties are capped at 24 across all strict schemas; we use none."""
        for path, node in self._objects(DIGEST_TOOL["input_schema"]):
            assert set(node.get("required", [])) == set(node.get("properties", {})), path

    def test_no_unsupported_json_schema_keywords(self):
        used = self._keywords(DIGEST_TOOL["input_schema"])
        assert not (used & self.UNSUPPORTED), f"unsupported in strict mode: {sorted(used & self.UNSUPPORTED)}"

    def test_min_items_only_uses_supported_values(self):
        """The strict subset allows minItems of 0 or 1 only."""

        def walk(node):
            if isinstance(node, dict):
                if "minItems" in node:
                    assert node["minItems"] in (0, 1), node["minItems"]
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(DIGEST_TOOL["input_schema"])


class TestTimeOfDayLabel:
    @pytest.mark.parametrize("hour", [0, 6, 7, 12])
    def test_morning(self, hour):
        assert time_of_day_label(hour) == "בוקר"

    @pytest.mark.parametrize("hour", [13, 19, 22, 23])
    def test_evening(self, hour):
        assert time_of_day_label(hour) == "ערב"


# ---------------------------------------------------------------------------
# format_telegram_message
# ---------------------------------------------------------------------------

class TestFormatTelegramMessage:
    URL = "https://telegra.ph/test"
    DIGEST = {
        "big_news": [
            {"headline": "כותרת ראשית", "links": ["https://t.me/ch/42"], "source": "@ch", "time": "06:45", "section": "conflict"},
        ],
        "minor_news": [],
    }

    def test_morning_label(self):
        assert "עדכון בוקר" in format_telegram_message(self.DIGEST, MORNING_IL, self.URL)

    def test_evening_label(self):
        assert "עדכון ערב" in format_telegram_message(self.DIGEST, EVENING_IL, self.URL)

    def test_local_time_in_title_not_utc(self):
        # 19:00 Israel time — title must show 19:00, not the UTC equivalent
        msg = format_telegram_message(self.DIGEST, EVENING_IL, self.URL)
        assert "19:00" in msg

    def test_morning_time_in_title(self):
        msg = format_telegram_message(self.DIGEST, MORNING_IL, self.URL)
        assert "07:00" in msg

    def test_headline_in_body(self):
        assert "כותרת ראשית" in format_telegram_message(self.DIGEST, MORNING_IL, self.URL)

    def test_source_in_body(self):
        assert "@ch" in format_telegram_message(self.DIGEST, MORNING_IL, self.URL)

    def test_item_time_in_body(self):
        assert "06:45" in format_telegram_message(self.DIGEST, MORNING_IL, self.URL)

    @pytest.mark.parametrize("section,emoji", [
        ("conflict", "⚔️"),
        ("politics", "🏛️"),
        ("world", "🌍"),
        ("deep", "📖"),
    ])
    def test_section_emoji_prefix(self, section, emoji):
        digest = {"big_news": [{"headline": "כותרת", "link": "https://t.me/x/1", "source": "@ch", "time": "07:00", "section": section}]}
        msg = format_telegram_message(digest, MORNING_IL, self.URL)
        assert emoji in msg

    def test_headline_has_separate_source_link(self):
        msg = format_telegram_message(self.DIGEST, MORNING_IL, self.URL)
        assert '<a href="https://t.me/ch/42">מקור</a>' in msg
        assert '>כותרת ראשית<' not in msg  # headline is plain text, not wrapped in anchor

    def test_multiple_links_shown_as_numbered_sources(self):
        digest = {"big_news": [{"headline": "כותרת", "links": ["https://t.me/x/1", "https://t.me/x/2"], "source": "@ch", "time": "07:00", "section": "conflict"}]}
        msg = format_telegram_message(digest, MORNING_IL, self.URL)
        assert "מקור 1" in msg
        assert "מקור 2" in msg

    def test_headline_without_links_still_renders(self):
        digest = {"big_news": [{"headline": "כותרת", "links": [], "source": "@ch", "time": "07:00", "section": "conflict"}]}
        msg = format_telegram_message(digest, MORNING_IL, self.URL)
        assert "⚔️ כותרת" in msg

    def test_source_is_linked_to_channel(self):
        msg = format_telegram_message(self.DIGEST, MORNING_IL, self.URL)
        assert '<a href="https://t.me/ch">@ch</a>' in msg

    def test_headlines_separated_by_blank_lines(self):
        digest = {"big_news": [
            {"headline": "א", "links": ["https://t.me/x/1"], "source": "@ch", "time": "07:00", "section": "conflict"},
            {"headline": "ב", "links": ["https://t.me/x/2"], "source": "@ch", "time": "07:01", "section": "politics"},
        ]}
        msg = format_telegram_message(digest, MORNING_IL, self.URL)
        assert "\n\n" in msg[msg.index("⚔️"):]  # blank line between headlines

    def test_telegraph_url_is_first(self):
        msg = format_telegram_message(self.DIGEST, MORNING_IL, self.URL)
        assert msg.startswith(self.URL)

    def test_no_headlines_still_has_url(self):
        msg = format_telegram_message({"big_news": [], "minor_news": []}, MORNING_IL, self.URL)
        assert self.URL in msg

    def test_items_with_empty_headline_skipped(self):
        digest = {"big_news": [{"headline": "", "links": [], "source": "@ch", "time": "07:00", "section": "conflict"}]}
        msg = format_telegram_message(digest, MORNING_IL, self.URL)
        assert "⚔️" not in msg


# ---------------------------------------------------------------------------
# extract_media_info
# ---------------------------------------------------------------------------

MISSING_ENV_FILE = '/nonexistent/dir/.env'


class TestLoadConfig:
    def test_all_required_present_builds_config(self):
        assert load_config(environ=dict(REQUIRED_ENV), env_file=MISSING_ENV_FILE) == make_config()

    def test_values_are_converted(self):
        environ = {**REQUIRED_ENV, 'API_ID': '987', 'CHANNEL_USERNAMES': ' a , b ,c ',
                   'PUBLIC_BASE_URL': 'https://x.test/d//'}
        cfg = load_config(environ=environ, env_file=MISSING_ENV_FILE)
        assert cfg.api_id == 987
        assert cfg.channel_usernames == ('a', 'b', 'c')
        assert cfg.public_base_url == 'https://x.test/d'

    def test_optional_settings_default_to_none(self):
        cfg = load_config(environ=dict(REQUIRED_ENV), env_file=MISSING_ENV_FILE)
        assert cfg.alert_chat_id is None
        assert cfg.whatsapp_channel_jid is None

    def test_optional_settings_are_read_when_set(self):
        environ = {**REQUIRED_ENV, 'BOT_TOKEN': 'tok', 'ALERT_CHAT_ID': '@op',
                   'WHATSAPP_CHANNEL_JID': '1@newsletter'}
        cfg = load_config(environ=environ, env_file=MISSING_ENV_FILE)
        assert (cfg.bot_token, cfg.alert_chat_id, cfg.whatsapp_channel_jid) == ('tok', '@op', '1@newsletter')

    @pytest.mark.parametrize('token', [None, ''])
    def test_missing_bot_token_stops_a_run_that_sends(self, token):
        environ = {**REQUIRED_ENV, 'BOT_TOKEN': token}
        if token is None:
            del environ['BOT_TOKEN']
        with pytest.raises(ConfigError, match="BOT_TOKEN is required: all Telegram sending goes through the bot"):
            load_config(environ=environ, env_file=MISSING_ENV_FILE)

    def test_bot_token_not_needed_when_nothing_is_sent(self):
        environ = {k: v for k, v in REQUIRED_ENV.items() if k != 'BOT_TOKEN'}
        assert load_config(environ=environ, env_file=MISSING_ENV_FILE, sending=False).bot_token is None

    @pytest.mark.parametrize('name', [n for n in REQUIRED_ENV if n != 'BOT_TOKEN'])
    def test_missing_required_setting_is_named(self, name):
        environ = {k: v for k, v in REQUIRED_ENV.items() if k != name}
        with pytest.raises(ConfigError, match=f"Environment variable '{name}' is not set"):
            load_config(environ=environ, env_file=MISSING_ENV_FILE)

    def test_env_file_overrides_environ(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("API_ID=999\n")
        cfg = load_config(environ={**REQUIRED_ENV, 'API_ID': '1'}, env_file=env)
        assert cfg.api_id == 999

    def test_env_file_supplies_settings_missing_from_environ(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("API_HASH=fromfile\n")
        environ = {k: v for k, v in REQUIRED_ENV.items() if k != 'API_HASH'}
        assert load_config(environ=environ, env_file=env).api_hash == 'fromfile'

    def test_does_not_write_to_os_environ(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("LOAD_CONFIG_PROBE=1\n")
        before = dict(os.environ)
        load_config(environ=dict(REQUIRED_ENV), env_file=env)
        assert dict(os.environ) == before

    def test_no_env_file_falls_back_to_environ_and_warns(self, tmp_path, caplog):
        with caplog.at_level('WARNING'):
            cfg = load_config(environ=dict(REQUIRED_ENV), env_file=tmp_path / "missing.env")
        assert cfg == make_config()
        assert "not found" in caplog.text

    def test_defaults_to_os_environ_and_dot_env_in_cwd(self, tmp_path, monkeypatch):
        for k, v in REQUIRED_ENV.items():
            monkeypatch.setenv(k, v)
        monkeypatch.chdir(tmp_path)  # no .env here
        assert load_config() == make_config()

    def test_import_with_empty_environment_succeeds(self, tmp_path):
        # Import must not read settings: with no env and no .env, it still loads.
        result = subprocess.run(
            [sys.executable, '-c', 'import digest'],
            cwd=tmp_path, env={'PYTHONPATH': str(REPO_ROOT)},
            capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr


class TestEnvFileParsing:
    """The .env reader is hand-rolled, so quoting rules are ours to get right."""

    def _load(self, tmp_path, line):
        env = tmp_path / ".env"
        env.write_text(line + "\n")
        return load_config(environ=dict(REQUIRED_ENV), env_file=env).whatsapp_channel_jid

    def test_bare_value(self, tmp_path):
        assert self._load(tmp_path, "WHATSAPP_CHANNEL_JID=123@newsletter") == "123@newsletter"

    def test_single_quotes_are_stripped(self, tmp_path):
        assert self._load(tmp_path, "WHATSAPP_CHANNEL_JID='123@newsletter'") == "123@newsletter"

    def test_double_quotes_are_stripped(self, tmp_path):
        assert self._load(tmp_path, 'WHATSAPP_CHANNEL_JID="123@newsletter"') == "123@newsletter"

    def test_trailing_whitespace_is_stripped(self, tmp_path):
        assert self._load(tmp_path, "WHATSAPP_CHANNEL_JID=123@newsletter   ") == "123@newsletter"

    def test_lone_quote_is_left_alone(self, tmp_path):
        # Not a matching pair, so it is part of the value.
        assert self._load(tmp_path, "WHATSAPP_CHANNEL_JID=it's") == "it's"

    def test_inner_quotes_survive(self, tmp_path):
        assert self._load(tmp_path, """WHATSAPP_CHANNEL_JID=a"b""") == 'a"b'


class TestFormatWhatsappMessage:
    URL = "https://telegra.ph/test"
    DIGEST = TestFormatTelegramMessage.DIGEST

    def test_page_url_first(self):
        assert format_whatsapp_message(self.DIGEST, MORNING_IL, self.URL).startswith(self.URL)

    def test_headline_and_local_time(self):
        msg = format_whatsapp_message(self.DIGEST, MORNING_IL, self.URL)
        assert "כותרת ראשית" in msg
        assert "07:00" in msg

    def test_no_html_markup(self):
        # WhatsApp renders no HTML — a stray <a href> would show up as literal text
        assert "<" not in format_whatsapp_message(self.DIGEST, MORNING_IL, self.URL)

    def test_empty_digest_is_just_url_and_title(self):
        msg = format_whatsapp_message({"big_news": [], "minor_news": []}, MORNING_IL, self.URL)
        assert msg == f"{self.URL}\n\n📰 עדכון בוקר לשעה 07:00 | 13.05.2026"


class TestSendWhatsapp:
    JID = "1@newsletter"

    @classmethod
    def _run(cls, proc_or_exc):
        kw = {"side_effect": proc_or_exc} if isinstance(proc_or_exc, Exception) else {"return_value": proc_or_exc}
        with patch("asyncio.create_subprocess_exec", AsyncMock(**kw)):
            return asyncio.run(send_whatsapp(make_config(whatsapp_channel_jid=cls.JID), "hi"))

    @staticmethod
    def _proc(returncode, stderr=b""):
        proc = MagicMock(returncode=returncode)
        proc.communicate = AsyncMock(return_value=(b"", stderr))
        return proc

    def test_nonzero_exit_reports_instead_of_raising(self):
        assert "boom" in self._run(self._proc(1, b"boom"))

    def test_spawn_failure_reports_instead_of_raising(self):
        assert "FileNotFoundError" in self._run(FileNotFoundError("node"))

    def test_success_returns_none(self):
        assert self._run(self._proc(0)) is None


# ---------------------------------------------------------------------------
# extract_external_links
# ---------------------------------------------------------------------------

class TestExtractExternalLinks:
    def _msg(self, text="", entities=None):
        msg = Mock()
        msg.text = text
        msg.entities = entities
        return msg

    def test_none_entities_returns_empty(self):
        assert extract_external_links(self._msg(entities=None)) == []

    def test_empty_entities_returns_empty(self):
        assert extract_external_links(self._msg(entities=[])) == []

    def test_text_url_entity_extracted(self):
        text = "visit https://example.com today"
        entities = [MessageEntityUrl(offset=6, length=19)]
        links = extract_external_links(self._msg(text=text, entities=entities))
        assert links == ["https://example.com"]

    def test_text_url_entity_with_tme_filtered_out(self):
        text = "see https://t.me/channel/123 for info"
        entities = [MessageEntityUrl(offset=4, length=24)]
        links = extract_external_links(self._msg(text=text, entities=entities))
        assert links == []

    def test_hyperlink_entity_extracted(self):
        entities = [MessageEntityTextUrl(offset=0, length=4, url="https://example.com")]
        links = extract_external_links(self._msg(text="link", entities=entities))
        assert links == ["https://example.com"]

    def test_hyperlink_tme_filtered_out(self):
        entities = [MessageEntityTextUrl(offset=0, length=4, url="https://t.me/ch/1")]
        links = extract_external_links(self._msg(text="link", entities=entities))
        assert links == []

    def test_duplicate_urls_deduplicated(self):
        text = "https://example.com https://example.com"
        entities = [
            MessageEntityUrl(offset=0, length=19),
            MessageEntityUrl(offset=20, length=19),
        ]
        links = extract_external_links(self._msg(text=text, entities=entities))
        assert links == ["https://example.com"]

    def test_order_of_first_appearance_preserved(self):
        entities = [
            MessageEntityTextUrl(offset=0, length=1, url="https://first.com"),
            MessageEntityTextUrl(offset=2, length=1, url="https://second.com"),
        ]
        links = extract_external_links(self._msg(text="a b", entities=entities))
        assert links == ["https://first.com", "https://second.com"]

    def test_non_url_entities_ignored(self):
        class MessageEntityBold:
            def __init__(self, offset, length):
                self.offset = offset
                self.length = length
        entities = [MessageEntityBold(offset=0, length=5)]
        links = extract_external_links(self._msg(text="hello", entities=entities))
        assert links == []

    def test_mirror_permalink_excluded(self):
        entities = [MessageEntityTextUrl(offset=0, length=4, url="https://abualiexpress.com/heb123456")]
        links = extract_external_links(self._msg(text="link", entities=entities))
        assert links == []

    def test_mirror_permalink_with_comments_fragment_excluded(self):
        entities = [MessageEntityTextUrl(offset=0, length=4, url="https://abualiexpress.com/heb123456#comments")]
        links = extract_external_links(self._msg(text="link", entities=entities))
        assert links == []

    def test_mirror_permalink_with_trailing_slash_excluded(self):
        entities = [MessageEntityTextUrl(offset=0, length=4, url="https://abualiexpress.co.il/heb789/")]
        links = extract_external_links(self._msg(text="link", entities=entities))
        assert links == []

    def test_genuine_external_link_kept(self):
        entities = [MessageEntityTextUrl(offset=0, length=4, url="https://go.amitsegal.co.il/abc123")]
        links = extract_external_links(self._msg(text="link", entities=entities))
        assert links == ["https://go.amitsegal.co.il/abc123"]


# ---------------------------------------------------------------------------
# build_html_page
# ---------------------------------------------------------------------------

class TestBuildHtmlPage:
    END_DATE = datetime(2026, 5, 13, 7, 0, tzinfo=LOCAL_TZ)

    DIGEST = {
        "date_range": "2026-05-13",
        "big_news": [
            {
                "headline": "כותרת גדולה",
                "summary": "סיכום חשוב",
                "links": ["https://t.me/ch/100"],
                "section": "conflict",
                "source": "@ch",
                "time": "06:00",
            }
        ],
        "minor_news": [
            {
                "headline": "כותרת קטנה",
                "links": ["https://t.me/ch/200"],
                "section": "politics",
                "source": "@ch",
                "time": "05:00",
            }
        ],
    }

    SOURCE_MAP = {
        "https://t.me/ch/100": {
            "text": "טקסט מקורי",
            "media_type": None,
            "video_duration": None,
            "external_links": ["https://ynet.co.il/article"],
        },
        "https://t.me/ch/200": {
            "text": "טקסט קטן",
            "media_type": "photo",
            "video_duration": None,
            "external_links": [],
        },
    }

    def _build(self, digest=None, source_map=None):
        return build_html_page(
            digest if digest is not None else self.DIGEST,
            source_map if source_map is not None else self.SOURCE_MAP,
            self.END_DATE,
        )

    def test_returns_doctype_html(self):
        assert self._build().startswith("<!DOCTYPE html>")

    def test_lang_he_dir_rtl(self):
        page = self._build()
        assert 'lang="he"' in page
        assert 'dir="rtl"' in page

    def test_no_external_css_links(self):
        assert "<link" not in self._build()

    def test_style_tag_present(self):
        assert "<style>" in self._build()

    def test_conflict_section_present(self):
        assert "עדכוני לחימה והסכסוך" in self._build()

    def test_politics_section_present(self):
        assert "פוליטיקה ישראלית" in self._build()

    def test_world_section_omitted_when_empty(self):
        assert "כותרות נוספות" not in self._build()

    def test_big_news_headline_as_h4(self):
        assert "<h4>כותרת גדולה</h4>" in self._build()

    def test_big_news_summary_paragraph(self):
        assert "סיכום חשוב" in self._build()

    def test_embed_has_details_element(self):
        assert "<details>" in self._build()

    def test_embed_has_data_telegram_post(self):
        assert 'data-telegram-post="ch/100"' in self._build()

    def test_embed_minor_has_data_telegram_post(self):
        assert 'data-telegram-post="ch/200"' in self._build()

    def test_lazy_load_js_inlined(self):
        page = self._build()
        assert "telegram-widget.js?23" in page
        assert "<script>" in page

    def test_no_kishor_lemakhor_in_big_news(self):
        assert "קישור למקור" not in self._build()

    def test_no_source_bubble_markup(self):
        page = self._build()
        assert "source-bubble" not in page
        assert "פתח בטלגרם" not in page

    def test_minor_news_uses_ul(self):
        assert "<ul" in self._build()

    def test_minor_news_li_is_details(self):
        assert "<li><details>" in self._build()

    def test_minor_news_summary_has_chevron_after(self):
        assert "ul.minor-news li > details > summary::after" in self._build()

    def test_minor_news_summary_open_state_rule_present(self):
        assert "ul.minor-news li > details[open] > summary::after" in self._build()

    def test_minor_news_chevron_uses_logical_inline_positioning(self):
        page = self._build()
        style_start = page.index("<style>")
        style_end = page.index("</style>")
        css = page[style_start:style_end]
        assert "inset-inline-start" in css or "padding-inline-start" in css
        for line in css.splitlines():
            if "ul.minor-news li > details > summary" in line:
                assert "left:" not in line
                assert "padding-left" not in line

    def test_minor_news_webkit_marker_suppressed(self):
        assert "ul.minor-news li > details > summary::-webkit-details-marker" in self._build()

    def test_minor_news_markup_unchanged(self):
        page = self._build()
        assert "<li><details><summary>כותרת קטנה</summary>" in page

    def test_multiple_links_produce_multiple_embeds(self):
        digest = {
            "date_range": "2026-05-13",
            "big_news": [
                {
                    "headline": "כותרת",
                    "summary": "סיכום",
                    "links": ["https://t.me/ch/100", "https://t.me/ch2/200"],
                    "section": "conflict",
                    "source": "@ch",
                    "time": "06:00",
                }
            ],
            "minor_news": [],
        }
        page = build_html_page(digest, {}, self.END_DATE)
        assert 'data-telegram-post="ch/100"' in page
        assert 'data-telegram-post="ch2/200"' in page
        assert page.count("<details>") == 1

    def test_multiple_links_unified_into_single_button(self):
        digest = {
            "date_range": "2026-05-13",
            "big_news": [
                {
                    "headline": "כותרת",
                    "summary": "סיכום",
                    "links": ["https://t.me/ch/100", "https://t.me/ch2/200"],
                    "section": "conflict",
                    "source": "@ch",
                    "time": "06:00",
                }
            ],
            "minor_news": [],
        }
        page = build_html_page(digest, {}, self.END_DATE)
        assert "מקורות (2)" in page

    def test_empty_digest_renders_without_sections(self):
        digest = {"date_range": "2026-05-13", "big_news": [], "minor_news": []}
        page = build_html_page(digest, {}, self.END_DATE)
        assert "<!DOCTYPE html>" in page
        assert "עדכוני לחימה" not in page

    def test_further_reading_link_present_when_external_link_in_source_map(self):
        page = self._build()
        assert "להמשך קריאה ←" in page
        assert "https://ynet.co.il/article" in page

    def test_further_reading_link_absent_when_no_external_link(self):
        source_map_no_ext = {
            "https://t.me/ch/100": {
                "text": "טקסט",
                "media_type": None,
                "video_duration": None,
                "external_links": [],
            },
        }
        digest = {
            "date_range": "2026-05-13",
            "big_news": [
                {"headline": "כותרת", "summary": "סיכום", "links": ["https://t.me/ch/100"],
                 "section": "conflict", "source": "@ch", "time": "06:00"},
            ],
            "minor_news": [],
        }
        page = build_html_page(digest, source_map_no_ext, self.END_DATE)
        assert "להמשך קריאה ←" not in page

    def test_minor_news_never_shows_further_reading_link(self):
        source_map_with_ext = {
            "https://t.me/ch/200": {
                "text": "טקסט",
                "media_type": None,
                "video_duration": None,
                "external_links": ["https://external.com/article"],
            },
        }
        digest = {
            "date_range": "2026-05-13",
            "big_news": [],
            "minor_news": [
                {"headline": "כותרת קטנה", "links": ["https://t.me/ch/200"],
                 "section": "politics", "source": "@ch", "time": "05:00"},
            ],
        }
        page = build_html_page(digest, source_map_with_ext, self.END_DATE)
        assert "להמשך קריאה ←" not in page

    def test_sections_in_order(self):
        digest = {
            "date_range": "2026-05-13",
            "big_news": [
                {"headline": "a", "summary": "s", "links": ["https://t.me/ch/1"], "section": "world", "source": "@ch", "time": "06:00"},
                {"headline": "b", "summary": "s", "links": ["https://t.me/ch/2"], "section": "conflict", "source": "@ch", "time": "06:00"},
            ],
            "minor_news": [],
        }
        page = build_html_page(digest, {}, self.END_DATE)
        assert page.index("עדכוני לחימה") < page.index("כותרות נוספות")


# ---------------------------------------------------------------------------
# build_channel_sources — album (grouped_id) de-duplication
# ---------------------------------------------------------------------------

def _tg_msg(msg_id, text="", grouped_id=None, photo=False, video=False,
            file_duration=None, entities=None, dt=None):
    """Minimal Telethon-message stub for build_channel_sources."""
    m = Mock()
    m.id = msg_id
    m.text = text
    m.grouped_id = grouped_id
    m.photo = object() if photo else None
    m.video = object() if video else None
    m.document = None
    m.file = Mock()
    m.file.duration = file_duration
    m.entities = entities
    m.date = dt or datetime(2026, 5, 13, 6, 0, tzinfo=LOCAL_TZ)
    return m


class TestBuildChannelSourcesAlbums:
    # iter_messages yields newest-first; an album's caption commonly sits on the
    # oldest (lowest-id) member, encountered last.
    def _album(self):
        return [
            _tg_msg(102, text="", grouped_id=555, photo=True,
                    dt=datetime(2026, 5, 13, 6, 0, 2, tzinfo=LOCAL_TZ)),
            _tg_msg(101, text="", grouped_id=555, photo=True,
                    dt=datetime(2026, 5, 13, 6, 0, 1, tzinfo=LOCAL_TZ)),
            _tg_msg(100, text="כותרת האלבום", grouped_id=555, photo=True,
                    dt=datetime(2026, 5, 13, 6, 0, 0, tzinfo=LOCAL_TZ)),
        ]

    def test_album_collapses_to_single_source(self):
        strings, source_map = build_channel_sources(self._album(), "ch")
        assert len(source_map) == 1
        assert len(strings) == 1

    def test_album_caption_folded_from_any_member(self):
        _, source_map = build_channel_sources(self._album(), "ch")
        (entry,) = source_map.values()
        assert entry["text"] == "כותרת האלבום"

    def test_album_representative_is_anchor_lowest_id(self):
        # Embedding the album anchor (lowest id) reliably renders the whole album.
        _, source_map = build_channel_sources(self._album(), "ch")
        (link,) = source_map.keys()
        assert link == "https://t.me/ch/100"

    def test_distinct_posts_not_collapsed(self):
        msgs = [
            _tg_msg(200, text="סיפור א", grouped_id=None),
            _tg_msg(199, text="סיפור ב", grouped_id=None),
        ]
        _, source_map = build_channel_sources(msgs, "ch")
        assert len(source_map) == 2

    def test_two_separate_albums_kept_separate(self):
        msgs = [
            _tg_msg(300, text="א", grouped_id=1, photo=True),
            _tg_msg(301, text="", grouped_id=1, photo=True),
            _tg_msg(302, text="ב", grouped_id=2, photo=True),
            _tg_msg(303, text="", grouped_id=2, photo=True),
        ]
        _, source_map = build_channel_sources(msgs, "ch")
        assert len(source_map) == 2

    def test_album_with_video_member_marks_video(self):
        msgs = [
            _tg_msg(400, text="כותרת", grouped_id=9, photo=True),
            _tg_msg(401, text="", grouped_id=9, video=True, file_duration=42),
        ]
        strings, source_map = build_channel_sources(msgs, "ch")
        (entry,) = source_map.values()
        assert entry["media_type"] == "video"
        assert "[VIDEO:" in strings[0]

    def test_text_only_messages_unaffected(self):
        msgs = [_tg_msg(500, text="טקסט בלבד")]
        _, source_map = build_channel_sources(msgs, "ch")
        assert len(source_map) == 1

    def test_empty_service_message_skipped(self):
        msgs = [_tg_msg(600, text="")]  # no text, no media
        strings, source_map = build_channel_sources(msgs, "ch")
        assert strings == []
        assert source_map == {}

    def test_source_map_entry_has_sortable_ts(self):
        _, source_map = build_channel_sources([_tg_msg(700, text="x")], "ch")
        (entry,) = source_map.values()
        assert isinstance(entry["ts"], (int, float))

    def test_message_strings_oldest_first(self):
        msgs = [
            _tg_msg(800, text="חדש", dt=datetime(2026, 5, 13, 8, 0, tzinfo=LOCAL_TZ)),
            _tg_msg(799, text="ישן", dt=datetime(2026, 5, 13, 5, 0, tzinfo=LOCAL_TZ)),
        ]
        strings, _ = build_channel_sources(msgs, "ch")
        assert strings[0].index("ישן") >= 0
        assert "ישן" in strings[0] and "חדש" in strings[1]


class TestTextlessPostsLeftOutOfModelInput:
    @pytest.mark.parametrize("text", ["", "#", "🔥🔥 !!!"])
    def test_post_without_letters_or_digits_is_kept_but_not_sent(self, text):
        strings, source_map = build_channel_sources([_tg_msg(1, text=text, photo=True)], "ch")
        assert strings == []
        assert list(source_map) == ["https://t.me/ch/1"]

    def test_one_word_caption_is_sent(self):
        strings, _ = build_channel_sources([_tg_msg(1, text="לבנון", photo=True)], "ch")
        assert len(strings) == 1

    def test_album_with_a_caption_on_any_photo_is_sent(self):
        msgs = [_tg_msg(2, grouped_id=5, photo=True),
                _tg_msg(1, text="כותרת", grouped_id=5, photo=True)]
        strings, _ = build_channel_sources(msgs, "ch")
        assert len(strings) == 1


# ---------------------------------------------------------------------------
# build_html_page — chronological embed ordering (issue: sort by time)
# ---------------------------------------------------------------------------

class TestEmbedChronologicalOrder:
    END_DATE = datetime(2026, 5, 13, 7, 0, tzinfo=LOCAL_TZ)

    def test_embeds_sorted_earliest_first_across_authors(self):
        # Links listed late->early; later author irrelevant. Expect chronological.
        digest = {
            "date_range": "2026-05-13",
            "big_news": [{
                "headline": "כותרת", "summary": "סיכום",
                "links": ["https://t.me/chB/200", "https://t.me/chA/100"],
                "section": "conflict", "source": "@x", "time": "06:00",
            }],
            "minor_news": [],
        }
        source_map = {
            "https://t.me/chB/200": {"external_links": [], "ts": 2000.0},
            "https://t.me/chA/100": {"external_links": [], "ts": 1000.0},  # earlier
        }
        page = build_html_page(digest, source_map, self.END_DATE)
        assert page.index('data-telegram-post="chA/100"') < page.index('data-telegram-post="chB/200"')

    def test_minor_embeds_also_sorted(self):
        digest = {
            "date_range": "2026-05-13",
            "big_news": [],
            "minor_news": [{
                "headline": "כותרת", "section": "politics", "source": "@x", "time": "05:00",
                "links": ["https://t.me/ch/9", "https://t.me/ch/3"],
            }],
        }
        source_map = {
            "https://t.me/ch/9": {"external_links": [], "ts": 900.0},
            "https://t.me/ch/3": {"external_links": [], "ts": 300.0},  # earlier
        }
        page = build_html_page(digest, source_map, self.END_DATE)
        assert page.index('data-telegram-post="ch/3"') < page.index('data-telegram-post="ch/9"')

    def test_duplicate_links_collapse_to_single_embed(self):
        digest = {
            "date_range": "2026-05-13",
            "big_news": [{
                "headline": "כותרת", "summary": "סיכום",
                "links": ["https://t.me/ch/5", "https://t.me/ch/5"],
                "section": "conflict", "source": "@x", "time": "06:00",
            }],
            "minor_news": [],
        }
        page = build_html_page(digest, {}, self.END_DATE)
        assert page.count('data-telegram-post="ch/5"') == 1
        assert "מקור" in page and "מקורות" not in page  # single source label


# ---------------------------------------------------------------------------
# Channel-of-link parsing helper
# ---------------------------------------------------------------------------

class TestChannelOfLink:
    def test_standard_link(self):
        assert _channel_of_link("https://t.me/abualiexpress/12500") == "abualiexpress"

    def test_unparseable_returns_empty(self):
        assert _channel_of_link("https://example.com/foo") == ""

    def test_garbage_returns_empty(self):
        assert _channel_of_link("not-a-link") == ""


# ---------------------------------------------------------------------------
# Per-channel message stats (top block)
# ---------------------------------------------------------------------------

class TestComputeChannelStats:
    def test_multi_channel_counting(self):
        source_map = {
            "https://t.me/alpha/1": {},
            "https://t.me/alpha/2": {},
            "https://t.me/beta/9": {},
        }
        stats = compute_channel_stats(source_map)
        assert stats["per_channel"] == {"alpha": 2, "beta": 1}
        assert stats["total"] == 3

    def test_total_equals_sum_of_per_channel(self):
        source_map = {
            "https://t.me/alpha/1": {},
            "https://t.me/beta/2": {},
            "https://t.me/beta/3": {},
            "https://t.me/gamma/4": {},
        }
        stats = compute_channel_stats(source_map)
        assert stats["total"] == sum(stats["per_channel"].values())

    def test_ordered_by_descending_count_then_name(self):
        source_map = {
            "https://t.me/zeta/1": {},
            "https://t.me/alpha/1": {},
            "https://t.me/alpha/2": {},
        }
        # alpha (2) before zeta (1)
        assert list(compute_channel_stats(source_map)["per_channel"]) == ["alpha", "zeta"]

    def test_ties_broken_alphabetically(self):
        source_map = {
            "https://t.me/zeta/1": {},
            "https://t.me/alpha/1": {},
        }
        assert list(compute_channel_stats(source_map)["per_channel"]) == ["alpha", "zeta"]

    def test_empty_source_map(self):
        stats = compute_channel_stats({})
        assert stats == {"per_channel": {}, "total": 0}

    def test_unparseable_link_skipped(self):
        source_map = {
            "https://t.me/alpha/1": {},
            "https://example.com/foo": {},
        }
        stats = compute_channel_stats(source_map)
        assert stats["per_channel"] == {"alpha": 1}
        assert stats["total"] == 1


# ---------------------------------------------------------------------------
# Coverage diagnostics (bottom block)
# ---------------------------------------------------------------------------

class TestAdMessageClassification:
    """Ad Message detection (CONTEXT.md): disclosure marker + the body after it."""

    MARKER = "**°תוכן שיווקי**"
    POLITICAL_MARKER = "**°תוכן פוליטי במימון המטה הלאומי של פורום הניצחון**"
    AD_BODY = "🌙 חלומות מתוקים מתחילים עם כרית קמומיל לילדים 🌼"

    def test_marker_message_is_ad(self):
        source_map = {"https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 1.0}}
        assert classify_ad_messages(source_map) == {"https://t.me/abualiexpress/1"}

    def test_political_funding_marker_is_ad(self):
        source_map = {"https://t.me/abualiexpress/1": {"text": self.POLITICAL_MARKER, "ts": 1.0}}
        assert classify_ad_messages(source_map) == {"https://t.me/abualiexpress/1"}

    def test_marker_and_following_body_are_both_ads(self):
        source_map = {
            "https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": self.AD_BODY, "ts": 2.0},
        }
        assert classify_ad_messages(source_map) == {
            "https://t.me/abualiexpress/1",
            "https://t.me/abualiexpress/2",
        }

    def test_adjacency_does_not_chain_to_third_message(self):
        source_map = {
            "https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": self.AD_BODY, "ts": 2.0},
            "https://t.me/abualiexpress/3": {"text": "דובר צה\"ל: תקיפה בג'נין", "ts": 3.0},
        }
        assert "https://t.me/abualiexpress/3" not in classify_ad_messages(source_map)

    def test_adjacency_does_not_cross_channels(self):
        source_map = {
            "https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 1.0},
            "https://t.me/amitsegal/5": {"text": "ידיעה פוליטית", "ts": 2.0},
        }
        assert classify_ad_messages(source_map) == {"https://t.me/abualiexpress/1"}

    def test_adjacency_uses_timestamp_order_not_dict_order(self):
        source_map = {
            "https://t.me/abualiexpress/2": {"text": self.AD_BODY, "ts": 2.0},
            "https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 1.0},
        }
        assert "https://t.me/abualiexpress/2" in classify_ad_messages(source_map)

    def test_message_before_marker_is_not_an_ad(self):
        source_map = {
            "https://t.me/abualiexpress/1": {"text": "ידיעה אמיתית", "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": self.MARKER, "ts": 2.0},
        }
        assert classify_ad_messages(source_map) == {"https://t.me/abualiexpress/2"}

    def test_plain_news_message_is_not_an_ad(self):
        source_map = {
            "https://t.me/amitsegal/1": {"text": "הכלל פשוט: 15 גברים ייכנסו.", "ts": 1.0},
        }
        assert classify_ad_messages(source_map) == set()

    def test_marker_words_deep_in_body_are_ignored(self):
        # A real story that merely mentions marketing far past the opening.
        text = "כתבה ארוכה על שוק הפרסום. " * 10 + "תוכן שיווקי הוא מנוע צמיחה."
        source_map = {"https://t.me/amitsegal/1": {"text": text, "ts": 1.0}}
        assert classify_ad_messages(source_map) == set()

    @pytest.mark.parametrize("marker", ["°פרסום במימון המטה**", "תוכן במימון המטה"])
    def test_funding_disclosure_wording_marks_it_and_the_one_post_after(self, marker):
        source_map = {
            "https://t.me/abualiexpress/1": {"text": marker, "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": self.AD_BODY, "ts": 2.0},
            "https://t.me/abualiexpress/3": {"text": "דובר צה\"ל: תקיפה בג'נין", "ts": 3.0},
        }
        assert classify_ad_messages(source_map) == {
            "https://t.me/abualiexpress/1",
            "https://t.me/abualiexpress/2",
        }

    def test_news_mentioning_funding_is_not_an_ad(self):
        text = "הממשלה אישרה תוכנית במימון משרד הביטחון"
        source_map = {"https://t.me/amitsegal/1": {"text": text, "ts": 1.0}}
        assert classify_ad_messages(source_map) == set()

    def test_funding_disclosure_wording_deep_in_body_is_ignored(self):
        text = "כתבה ארוכה על שוק הפרסום. " * 10 + "תוכן במימון גורמים זרים."
        source_map = {"https://t.me/amitsegal/1": {"text": text, "ts": 1.0}}
        assert classify_ad_messages(source_map) == set()

    def test_missing_and_empty_text_is_not_an_ad(self):
        source_map = {
            "https://t.me/alpha/1": {"ts": 1.0},
            "https://t.me/alpha/2": {"text": "", "ts": 2.0},
            "https://t.me/alpha/3": {"text": None, "ts": 3.0},
        }
        assert classify_ad_messages(source_map) == set()

    def test_empty_source_map(self):
        assert classify_ad_messages({}) == set()


class TestTextlessPostAfterAnAd:
    @pytest.mark.parametrize("gap,is_ad", [(600.0, True), (601.0, False)])
    def test_photo_after_the_ad_body_is_part_of_the_ad_within_ten_minutes(self, gap, is_ad):
        source_map = _ch(p1=_post("°תוכן שיווקי", ts=0.0), p2=_post("כרית לילדים", ts=1.0),
                         p3=_post(ts=1.0 + gap))
        assert ("https://t.me/ch/3" in classify_ad_messages(source_map)) is is_ad

        result = attach_textless_posts({"big_news": [], "minor_news": []}, source_map)
        assert (result["minor_news"] == []) is is_ad

    def test_photo_straight_after_the_marker_is_still_an_ad(self):
        source_map = _ch(p1=_post("°תוכן שיווקי"), p2=_post(ts=3600.0))
        assert "https://t.me/ch/2" in classify_ad_messages(source_map)


class TestComputeCoverage:
    def test_one_unreferenced_link_classified_uncovered(self):
        digest = {
            "big_news": [
                {"links": ["https://t.me/alpha/1"], "section": "conflict"},
            ],
            "minor_news": [
                {"links": ["https://t.me/beta/9"], "section": "world"},
            ],
        }
        source_map = {
            "https://t.me/alpha/1": {"ts": 1.0},
            "https://t.me/beta/9": {"ts": 2.0},
            "https://t.me/beta/10": {"ts": 3.0},  # never referenced
        }
        cov = compute_coverage(digest, source_map)
        assert cov["total"] == 3
        assert cov["covered"] == 2
        assert cov["uncovered"] == ["https://t.me/beta/10"]
        # covered + uncovered == total, no double counting
        assert cov["covered"] + len(cov["uncovered"]) == cov["total"]

    def test_per_channel_covered_total(self):
        digest = {
            "big_news": [{"links": ["https://t.me/alpha/1"], "section": "conflict"}],
            "minor_news": [],
        }
        source_map = {
            "https://t.me/alpha/1": {"ts": 1.0},
            "https://t.me/alpha/2": {"ts": 2.0},  # uncovered
        }
        cov = compute_coverage(digest, source_map)
        assert cov["per_channel"]["alpha"] == {"covered": 1, "total": 2}

    def test_full_coverage(self):
        digest = {
            "big_news": [{"links": ["https://t.me/alpha/1"], "section": "conflict"}],
            "minor_news": [{"links": ["https://t.me/beta/9"], "section": "world"}],
        }
        source_map = {
            "https://t.me/alpha/1": {"ts": 1.0},
            "https://t.me/beta/9": {"ts": 2.0},
        }
        cov = compute_coverage(digest, source_map)
        assert cov["covered"] == cov["total"] == 2
        assert cov["uncovered"] == []

    def test_legacy_single_link_field_counts_as_covered(self):
        digest = {
            "big_news": [{"link": "https://t.me/alpha/1", "section": "conflict"}],
            "minor_news": [],
        }
        source_map = {"https://t.me/alpha/1": {"ts": 1.0}}
        cov = compute_coverage(digest, source_map)
        assert cov["covered"] == 1
        assert cov["uncovered"] == []

    def test_uncovered_ordered_by_timestamp(self):
        digest = {"big_news": [], "minor_news": []}
        source_map = {
            "https://t.me/alpha/9": {"ts": 900.0},
            "https://t.me/alpha/3": {"ts": 300.0},  # earlier
        }
        cov = compute_coverage(digest, source_map)
        assert cov["uncovered"] == ["https://t.me/alpha/3", "https://t.me/alpha/9"]

    def test_empty_source_map(self):
        cov = compute_coverage({"big_news": [], "minor_news": []}, {})
        assert cov["covered"] == 0
        assert cov["total"] == 0
        assert cov["per_channel"] == {}
        assert cov["uncovered"] == []
        assert cov["uncovered_ads"] == []
        assert cov["uncovered_real"] == []
        assert cov["ads"] == 0
        assert cov["real_covered"] == 0
        assert cov["real_total"] == 0

    def test_uncovered_split_into_ads_and_real(self):
        digest = {"big_news": [], "minor_news": []}
        source_map = {
            "https://t.me/abualiexpress/1": {"text": "**°תוכן שיווקי**", "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": "כרית קמומיל לילדים", "ts": 2.0},
            "https://t.me/abualiexpress/3": {"text": "תקיפה בג'נין", "ts": 3.0},
        }
        cov = compute_coverage(digest, source_map)
        assert cov["uncovered_ads"] == [
            "https://t.me/abualiexpress/1",
            "https://t.me/abualiexpress/2",
        ]
        assert cov["uncovered_real"] == ["https://t.me/abualiexpress/3"]
        # the split partitions uncovered exactly
        assert len(cov["uncovered_ads"]) + len(cov["uncovered_real"]) == len(cov["uncovered"])

    def test_raw_coverage_numbers_unchanged_by_ads(self):
        digest = {"big_news": [], "minor_news": []}
        source_map = {
            "https://t.me/abualiexpress/1": {"text": "**°תוכן שיווקי**", "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": "כרית קמומיל לילדים", "ts": 2.0},
            "https://t.me/abualiexpress/3": {"text": "תקיפה בג'נין", "ts": 3.0},
        }
        cov = compute_coverage(digest, source_map)
        assert cov["covered"] == 0
        assert cov["total"] == 3
        assert cov["per_channel"]["abualiexpress"] == {"covered": 0, "total": 3}

    def test_real_coverage_excludes_ads(self):
        digest = {
            "big_news": [{"links": ["https://t.me/abualiexpress/3"], "section": "conflict"}],
            "minor_news": [],
        }
        source_map = {
            "https://t.me/abualiexpress/1": {"text": "**°תוכן שיווקי**", "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": "כרית קמומיל לילדים", "ts": 2.0},
            "https://t.me/abualiexpress/3": {"text": "תקיפה בג'נין", "ts": 3.0},
            "https://t.me/abualiexpress/4": {"text": "ידיעה שנשמטה", "ts": 4.0},
        }
        cov = compute_coverage(digest, source_map)
        assert cov["ads"] == 2
        assert (cov["covered"], cov["total"]) == (1, 4)          # raw: 25%
        assert (cov["real_covered"], cov["real_total"]) == (1, 2)  # adjusted: 50%
        assert cov["uncovered_real"] == ["https://t.me/abualiexpress/4"]

    def test_ad_that_was_covered_counts_as_ad_not_real(self):
        digest = {
            "big_news": [{"links": ["https://t.me/abualiexpress/1"], "section": "world"}],
            "minor_news": [],
        }
        source_map = {
            "https://t.me/abualiexpress/1": {"text": "**°תוכן שיווקי**", "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": "כרית קמומיל לילדים", "ts": 2.0},
        }
        cov = compute_coverage(digest, source_map)
        assert cov["ads"] == 2
        assert cov["real_total"] == 0
        assert cov["uncovered_real"] == []
        assert cov["uncovered_ads"] == ["https://t.me/abualiexpress/2"]

    def test_all_uncovered_are_ads(self):
        digest = {
            "big_news": [{"links": ["https://t.me/abualiexpress/3"], "section": "conflict"}],
            "minor_news": [],
        }
        source_map = {
            "https://t.me/abualiexpress/1": {"text": "**°תוכן שיווקי**", "ts": 1.0},
            "https://t.me/abualiexpress/2": {"text": "כרית קמומיל לילדים", "ts": 2.0},
            "https://t.me/abualiexpress/3": {"text": "תקיפה בג'נין", "ts": 3.0},
        }
        cov = compute_coverage(digest, source_map)
        assert cov["uncovered_real"] == []
        assert (cov["real_covered"], cov["real_total"]) == (1, 1)


# ---------------------------------------------------------------------------
# Rendered HTML: stats header + coverage footer
# ---------------------------------------------------------------------------

class TestHtmlStatsAndCoverageBlocks:
    END_DATE = datetime(2026, 5, 13, 7, 0, tzinfo=LOCAL_TZ)

    DIGEST = {
        "date_range": "2026-05-13",
        "big_news": [
            {
                "headline": "כותרת גדולה", "summary": "סיכום",
                "links": ["https://t.me/alpha/1"],
                "section": "conflict", "source": "@alpha", "time": "06:00",
            }
        ],
        "minor_news": [
            {
                "headline": "כותרת קטנה",
                "links": ["https://t.me/beta/9"],
                "section": "world", "source": "@beta", "time": "05:00",
            }
        ],
    }

    def _source_map(self, with_uncovered):
        sm = {
            "https://t.me/alpha/1": {"text": "טקסט אלפא", "ts": 1.0, "time": "06:00", "external_links": []},
            "https://t.me/beta/9": {"text": "טקסט בטא", "ts": 2.0, "time": "05:00", "external_links": []},
        }
        if with_uncovered:
            sm["https://t.me/beta/10"] = {"text": "הודעה לא מסוקרת", "ts": 3.0, "time": "07:00", "external_links": []}
        return sm

    def test_channel_stats_block_present_at_top(self):
        page = build_html_page(self.DIGEST, self._source_map(False), self.END_DATE)
        assert 'class="channel-stats"' in page
        # appears after header, before main
        assert page.index('class="channel-stats"') > page.index("<header>")
        assert page.index('class="channel-stats"') < page.index("<main>")

    def test_channel_stats_per_channel_lines_and_total(self):
        page = build_html_page(self.DIGEST, self._source_map(False), self.END_DATE)
        assert "@alpha — 1 הודעות" in page
        assert "@beta — 1 הודעות" in page
        assert 'class="stats-total"' in page
        assert "2 הודעות" in page  # total

    def test_diagnostics_block_present_at_bottom(self):
        page = build_html_page(self.DIGEST, self._source_map(False), self.END_DATE)
        assert 'class="diagnostics"' in page
        assert page.index('class="diagnostics"') > page.index("</main>")

    def test_all_covered_statement_when_full(self):
        page = build_html_page(self.DIGEST, self._source_map(False), self.END_DATE)
        assert "כל ההודעות סוקרו" in page
        assert "סוקרו 2 מתוך 2 הודעות" in page

    def test_uncovered_details_lists_clickable_link(self):
        page = build_html_page(self.DIGEST, self._source_map(True), self.END_DATE)
        assert "<details" in page
        assert "1 הודעות תוכן שלא סוקרו" in page
        assert 'href="https://t.me/beta/10"' in page
        assert "סוקרו 2 מתוך 3 הודעות" in page

    def test_blocks_omitted_for_empty_source_map(self):
        page = build_html_page(self.DIGEST, {}, self.END_DATE)
        assert 'class="channel-stats"' not in page
        assert 'class="diagnostics"' not in page

    MARKER = "**°תוכן שיווקי**"

    def _source_map_with(self, extras):
        sm = self._source_map(False)
        sm.update(extras)
        return sm

    def test_ad_only_uncovered_shows_no_warning(self):
        sm = self._source_map_with({
            "https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 3.0, "time": "07:00", "external_links": []},
            "https://t.me/abualiexpress/2": {"text": "כרית קמומיל לילדים", "ts": 4.0, "time": "07:02", "external_links": []},
        })
        page = build_html_page(self.DIGEST, sm, self.END_DATE)
        assert 'class="diagnostics-warning"' not in page
        assert "2 הודעות שיווקיות שדולגו (כצפוי)" in page
        assert "כל הודעות התוכן סוקרו בעדכון. ✓" in page

    def test_ad_group_is_expandable_not_hidden(self):
        sm = self._source_map_with({
            "https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 3.0, "time": "07:00", "external_links": []},
        })
        page = build_html_page(self.DIGEST, sm, self.END_DATE)
        assert '<details class="uncovered-ads">' in page
        assert 'href="https://t.me/abualiexpress/1"' in page

    def test_real_uncovered_shows_warning(self):
        page = build_html_page(self.DIGEST, self._source_map(True), self.END_DATE)
        assert 'class="diagnostics-warning"' in page
        assert "1 הודעות תוכן לא סוקרו בעדכון" in page
        assert '<details class="uncovered-real" open>' in page

    def test_mixed_uncovered_renders_both_groups(self):
        sm = self._source_map_with({
            "https://t.me/beta/10": {"text": "ידיעה שנשמטה", "ts": 3.0, "time": "07:00", "external_links": []},
            "https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 4.0, "time": "07:05", "external_links": []},
            "https://t.me/abualiexpress/2": {"text": "כרית קמומיל לילדים", "ts": 5.0, "time": "07:07", "external_links": []},
        })
        page = build_html_page(self.DIGEST, sm, self.END_DATE)
        assert 'class="diagnostics-warning"' in page
        assert "1 הודעות תוכן שלא סוקרו" in page
        assert "2 הודעות שיווקיות שדולגו (כצפוי)" in page
        # the dropped story is listed in the real group, above the ad group
        assert page.index('class="uncovered-real"') < page.index('class="uncovered-ads"')

    def test_raw_and_adjusted_coverage_lines_both_present(self):
        sm = self._source_map_with({
            "https://t.me/abualiexpress/1": {"text": self.MARKER, "ts": 3.0, "time": "07:00", "external_links": []},
            "https://t.me/abualiexpress/2": {"text": "כרית קמומיל לילדים", "ts": 4.0, "time": "07:02", "external_links": []},
        })
        page = build_html_page(self.DIGEST, sm, self.END_DATE)
        assert "סוקרו 2 מתוך 4 הודעות" in page                       # raw, unchanged
        assert "כיסוי תוכן: סוקרו 2 מתוך 2 הודעות, ללא 2 הודעות שיווקיות" in page

    def test_adjusted_line_omitted_when_no_ads(self):
        page = build_html_page(self.DIGEST, self._source_map(False), self.END_DATE)
        assert "כיסוי תוכן:" not in page
        assert "כל ההודעות סוקרו בעדכון. ✓" in page


# ---------------------------------------------------------------------------
# Integration helpers
# ---------------------------------------------------------------------------

def _async_iter_factory(messages):
    """Returns a side_effect for iter_messages: fresh async generator per call."""
    async def _gen(*args, **kwargs):
        for m in messages:
            yield m
    return lambda *a, **kw: _gen()


def _mock_tg_client(messages):
    """TelegramClient mock where only the two network calls are faked."""
    client = AsyncMock()
    entity = Mock()
    entity.title = "Test Channel"
    client.get_entity = AsyncMock(return_value=entity)
    client.iter_messages = MagicMock(side_effect=_async_iter_factory(messages))
    return client


def _anthropic_stub(big_news=None, minor_news=None, date_range="2026-05-13 10:00 - 2026-05-13 12:00 Israel"):
    """Stub Anthropic response containing a single publish_digest tool_use block."""
    block = Mock()
    block.type = "tool_use"
    block.input = {
        "date_range": date_range,
        "big_news": list(big_news or []),
        "minor_news": list(minor_news or []),
    }
    resp = Mock()
    resp.content = [block]
    resp.stop_reason = "tool_use"
    resp.usage = Mock(output_tokens=1234)
    return resp


def _anthropic_stub_raw(big_news, minor_news=None, date_range="2026-05-13 10:00 - 2026-05-13 12:00 Israel"):
    """Like _anthropic_stub but passes the tool_use input through verbatim, so a
    test can reproduce a malformed field (e.g. big_news as an unparseable string)."""
    block = Mock()
    block.type = "tool_use"
    block.input = {
        "date_range": date_range,
        "big_news": big_news,
        "minor_news": [] if minor_news is None else minor_news,
    }
    resp = Mock()
    resp.content = [block]
    resp.stop_reason = "tool_use"
    resp.usage = Mock(output_tokens=1234)
    return resp


# ---------------------------------------------------------------------------
# fetch_messages integration (mocks only Telethon network calls)
# ---------------------------------------------------------------------------

class TestFetchMessagesIntegration:
    START = datetime(2026, 5, 13, 8, 0, tzinfo=UTC)
    END   = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
    IN_WINDOW = datetime(2026, 5, 13, 10, 0, tzinfo=UTC)

    def test_single_message_produces_string_and_source_entry(self):
        msg = _tg_msg(100, text="כותרת", dt=self.IN_WINDOW)
        strings, source_map = asyncio.run(
            fetch_messages(_mock_tg_client([msg]), "ch", self.START, self.END)
        )
        assert len(strings) == 1
        assert "https://t.me/ch/100" in source_map
        assert "https://t.me/ch/100" in strings[0]

    def test_message_before_window_is_excluded(self):
        msg = _tg_msg(99, text="ישן", dt=datetime(2026, 5, 13, 6, 0, tzinfo=UTC))
        strings, _ = asyncio.run(
            fetch_messages(_mock_tg_client([msg]), "ch", self.START, self.END)
        )
        assert strings == []

    def test_album_collapses_through_build_channel_sources(self):
        album = [
            _tg_msg(102, text="", grouped_id=555, photo=True, dt=self.IN_WINDOW),
            _tg_msg(101, text="", grouped_id=555, photo=True, dt=self.IN_WINDOW),
            _tg_msg(100, text="כותרת האלבום", grouped_id=555, photo=True, dt=self.IN_WINDOW),
        ]
        strings, source_map = asyncio.run(
            fetch_messages(_mock_tg_client(album), "ch", self.START, self.END)
        )
        assert len(source_map) == 1
        assert len(strings) == 1
        assert "https://t.me/ch/100" in source_map  # anchor = lowest id

    def test_source_map_entry_has_required_fields(self):
        msg = _tg_msg(100, text="טקסט", dt=self.IN_WINDOW)
        _, source_map = asyncio.run(
            fetch_messages(_mock_tg_client([msg]), "ch", self.START, self.END)
        )
        entry = source_map["https://t.me/ch/100"]
        for field in ("text", "media_type", "ts", "time", "external_links"):
            assert field in entry

    def test_iter_messages_called_with_end_date_as_offset(self):
        client = _mock_tg_client([])
        asyncio.run(fetch_messages(client, "ch", self.START, self.END))
        _, kwargs = client.iter_messages.call_args
        assert kwargs.get("offset_date") == self.END

    def test_get_entity_error_returns_empty(self):
        client = AsyncMock()
        client.get_entity = AsyncMock(side_effect=Exception("not found"))
        strings, source_map = asyncio.run(
            fetch_messages(client, "ch", self.START, self.END)
        )
        assert strings == []
        assert source_map == {}

    def test_message_strings_oldest_first(self):
        newer = _tg_msg(200, text="חדש", dt=datetime(2026, 5, 13, 11, 0, tzinfo=UTC))
        older = _tg_msg(100, text="ישן",  dt=datetime(2026, 5, 13, 9,  0, tzinfo=UTC))
        strings, _ = asyncio.run(
            fetch_messages(_mock_tg_client([newer, older]), "ch", self.START, self.END)
        )
        assert len(strings) == 2
        assert "ישן"  in strings[0]
        assert "חדש" in strings[1]


# ---------------------------------------------------------------------------
# create_digest integration (mocks only Anthropic API call)
# ---------------------------------------------------------------------------

class TestCreateDigestIntegration:
    START = datetime(2026, 5, 13, 8,  0, tzinfo=UTC)
    END   = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)

    def test_client_is_built_with_the_api_key_it_is_given(self):
        p, _ = self._patch_ac(_anthropic_stub(big_news=[]))
        with p as anthropic_cls:
            asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "sk-given"))
        assert anthropic_cls.call_args.kwargs["api_key"] == "sk-given"

    def _patch_ac(self, response):
        mock_ac = AsyncMock()
        inner = MagicMock()
        inner.get_final_message = AsyncMock(return_value=response)
        stream_cm = MagicMock()
        stream_cm.__aenter__ = AsyncMock(return_value=inner)
        stream_cm.__aexit__ = AsyncMock(return_value=False)
        mock_ac.messages.stream = MagicMock(return_value=stream_cm)
        return patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac), mock_ac

    def test_returns_normalized_digest_on_success(self):
        resp = _anthropic_stub(big_news=[{
            "headline": "כותרת", "summary": "סיכום",
            "links": ["https://t.me/ch/1"],
            "section": "conflict", "source": "@ch", "time": "08:00",
        }])
        p, _ = self._patch_ac(resp)
        with p:
            result = asyncio.run(create_digest(
                {"ch": ["[08:00] כותרת\nLink: https://t.me/ch/1"]}, self.START, self.END, "test-key"
            ))
        assert result is not None
        assert result["big_news"][0]["headline"] == "כותרת"
        assert result["big_news"][0]["links"] == ["https://t.me/ch/1"]

    def test_empty_channel_dict_returns_none_without_api_call(self):
        p, mock_ac = self._patch_ac(_anthropic_stub())
        with p:
            result = asyncio.run(create_digest({}, self.START, self.END, "test-key"))
        assert result is None
        mock_ac.messages.stream.assert_not_called()

    def test_no_tool_use_block_returns_none(self):
        resp = Mock()
        resp.content = []
        resp.stop_reason = "end_turn"
        resp.usage = Mock(output_tokens=10)
        p, _ = self._patch_ac(resp)
        with p:
            result = asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "test-key"))
        assert result is None

    def test_api_called_with_publish_digest_tool(self):
        p, mock_ac = self._patch_ac(_anthropic_stub())
        with p:
            asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "test-key"))
        kwargs = mock_ac.messages.stream.call_args.kwargs
        assert kwargs["tool_choice"] == {"type": "tool", "name": "publish_digest"}

    def test_channel_messages_appear_in_prompt(self):
        p, mock_ac = self._patch_ac(_anthropic_stub())
        with p:
            asyncio.run(create_digest(
                {"mychannel": ["[08:00] חדשות חשובות\nLink: https://t.me/mychannel/5"]},
                self.START, self.END, "test-key",
            ))
        user_content = mock_ac.messages.stream.call_args.kwargs["messages"][0]["content"]
        assert "@mychannel" in user_content
        assert "חדשות חשובות" in user_content

    def test_normalize_digest_applied_to_response(self):
        """legacy link field promoted to links[] via the real normalize_digest path."""
        resp = _anthropic_stub(big_news=[{
            "headline": "כ", "summary": "ס",
            "link": "https://t.me/ch/1",  # singular — should be promoted
            "section": "conflict", "source": "@ch", "time": "08:00",
        }])
        p, _ = self._patch_ac(resp)
        with p:
            result = asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "test-key"))
        item = result["big_news"][0]
        assert "link" not in item
        assert item["links"] == ["https://t.me/ch/1"]

    def test_truncated_response_returns_none(self):
        resp = _anthropic_stub(big_news=[{
            "headline": "כותרת", "summary": "סיכום",
            "links": ["https://t.me/ch/1"],
            "section": "conflict", "source": "@ch", "time": "08:00",
        }])
        resp.stop_reason = "max_tokens"
        p, _ = self._patch_ac(resp)
        with p:
            result = asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "test-key"))
        assert result is None

    def test_unparseable_big_news_returns_none(self):
        """The 2026-08-28 failure mode, at the create_digest boundary."""
        resp = _anthropic_stub_raw(big_news='[{"headline": "כותרת", ')
        p, _ = self._patch_ac(resp)
        with p:
            result = asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "test-key"))
        assert result is None

    def test_valid_json_string_big_news_still_parses(self):
        """The legitimate SDK quirk this defensive branch exists for must still work."""
        resp = _anthropic_stub_raw(big_news=json.dumps([{
            "headline": "כותרת", "summary": "סיכום",
            "links": ["https://t.me/ch/1"],
            "section": "conflict", "source": "@ch", "time": "08:00",
        }]))
        p, _ = self._patch_ac(resp)
        with p:
            result = asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "test-key"))
        assert result is not None
        assert result["big_news"][0]["headline"] == "כותרת"
        assert result["big_news"][0]["links"] == ["https://t.me/ch/1"]

    def test_near_limit_diagnostics_true(self):
        resp = _anthropic_stub(big_news=[{
            "headline": "כותרת", "summary": "סיכום",
            "links": ["https://t.me/ch/1"],
            "section": "conflict", "source": "@ch", "time": "08:00",
        }])
        resp.usage = Mock(output_tokens=50000)
        p, _ = self._patch_ac(resp)
        with p:
            result = asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "test-key"))
        assert result["_diagnostics"]["near_limit"] is True

    def test_near_limit_diagnostics_false(self):
        resp = _anthropic_stub(big_news=[{
            "headline": "כותרת", "summary": "סיכום",
            "links": ["https://t.me/ch/1"],
            "section": "conflict", "source": "@ch", "time": "08:00",
        }])
        resp.usage = Mock(output_tokens=1234)
        p, _ = self._patch_ac(resp)
        with p:
            result = asyncio.run(create_digest({"ch": ["msg"]}, self.START, self.END, "test-key"))
        assert result["_diagnostics"]["near_limit"] is False

    def test_html_warning_rendered_when_near_limit(self):
        digest = {
            "date_range": "2026-05-13",
            "big_news": [{
                "headline": "כותרת", "summary": "סיכום",
                "links": ["https://t.me/ch/1"],
                "section": "conflict", "source": "@ch", "time": "08:00",
            }],
            "minor_news": [],
            "_diagnostics": {"output_tokens": 50000, "max_output_tokens": 64000, "near_limit": True},
        }
        source_map = {"https://t.me/ch/1": {"text": "כותרת", "media_type": None,
                                            "video_duration": None, "external_links": [],
                                            "time": "08:00", "ts": 1.0}}
        page = build_html_page(digest, source_map, self.END)
        assert "מגבלת המודל" in page

    def test_html_warning_absent_without_diagnostics(self):
        digest = {
            "date_range": "2026-05-13",
            "big_news": [{
                "headline": "כותרת", "summary": "סיכום",
                "links": ["https://t.me/ch/1"],
                "section": "conflict", "source": "@ch", "time": "08:00",
            }],
            "minor_news": [],
        }
        source_map = {"https://t.me/ch/1": {"text": "כותרת", "media_type": None,
                                            "video_duration": None, "external_links": [],
                                            "time": "08:00", "ts": 1.0}}
        page = build_html_page(digest, source_map, self.END)
        assert "מגבלת המודל" not in page


# ---------------------------------------------------------------------------
# main() pipeline (mocks TelegramClient + Anthropic at the network boundary)
# ---------------------------------------------------------------------------

class TestMainPipeline:
    # Explicit window passed via --startdate/--enddate so tests are date-independent.
    IN_WINDOW   = datetime(2026, 5, 13, 10, 0, tzinfo=UTC)
    _DATE_ARGS  = ['--startdate', '2026-05-13 08:00', '--enddate', '2026-05-13 12:00']

    def _setup(self, messages, big_news=None, resp=None):
        mock_tg = _mock_tg_client(messages)
        if resp is None:
            resp = _anthropic_stub(big_news=big_news or [{
                "headline": "כותרת", "summary": "סיכום",
                "links": ["https://t.me/ch/100"],
                "section": "conflict", "source": "@ch", "time": "10:00",
            }])
        mock_ac = AsyncMock()
        inner = MagicMock()
        inner.get_final_message = AsyncMock(return_value=resp)
        stream_cm = MagicMock()
        stream_cm.__aenter__ = AsyncMock(return_value=inner)
        stream_cm.__aexit__ = AsyncMock(return_value=False)
        mock_ac.messages.stream = MagicMock(return_value=stream_cm)
        return mock_tg, mock_ac

    def test_html_written_with_digest_content(self, tmp_path):
        msg = _tg_msg(100, text="חדשות", dt=self.IN_WINDOW)
        mock_tg, mock_ac = self._setup([msg])
        output = str(tmp_path / "out.html")

        with patch('digest.TelegramClient', return_value=mock_tg), \
             patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac), \
             patch('sys.argv', ['digest.py', '--dry-run', '--output', output] + self._DATE_ARGS):
            asyncio.run(main())

        html = (tmp_path / "out.html").read_text()
        assert "<!DOCTYPE html>" in html
        assert "כותרת" in html

    def test_no_messages_skips_claude_and_does_not_write_html(self, tmp_path):
        mock_tg, mock_ac = self._setup([])  # iter_messages yields nothing
        output = str(tmp_path / "out.html")

        with patch('digest.TelegramClient', return_value=mock_tg), \
             patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac), \
             patch('sys.argv', ['digest.py', '--dry-run', '--output', output] + self._DATE_ARGS):
            asyncio.run(main())

        mock_ac.messages.stream.assert_not_called()
        assert not (tmp_path / "out.html").exists()

    def _run_expecting_failure(self, tmp_path, resp):
        """Run the full pipeline with a broken Claude response; return the output path."""
        msg = _tg_msg(100, text="חדשות", dt=self.IN_WINDOW)
        mock_tg, mock_ac = self._setup([msg], resp=resp)
        output = str(tmp_path / "out.html")

        with patch('digest.TelegramClient', return_value=mock_tg), \
             patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac), \
             patch('sys.argv', ['digest.py', '--output', output] + self._DATE_ARGS):
            with pytest.raises(SystemExit) as exc:
                asyncio.run(main())

        assert exc.value.code != 0
        return mock_tg, tmp_path / "out.html"

    def test_unparseable_digest_exits_nonzero_without_publishing(self, tmp_path):
        """The 2026-08-28 incident end-to-end: no HTML page, no Telegram post, exit 1."""
        resp = _anthropic_stub_raw(big_news='[{"headline": "כותרת", ')
        mock_tg, html_path = self._run_expecting_failure(tmp_path, resp)

        assert not html_path.exists()
        mock_tg.send_message.assert_not_called()
        mock_tg.disconnect.assert_awaited()

    def test_max_tokens_truncation_exits_nonzero_without_publishing(self, tmp_path):
        resp = _anthropic_stub(big_news=[{
            "headline": "כותרת", "summary": "סיכום",
            "links": ["https://t.me/ch/100"],
            "section": "conflict", "source": "@ch", "time": "10:00",
        }])
        resp.stop_reason = "max_tokens"
        mock_tg, html_path = self._run_expecting_failure(tmp_path, resp)

        assert not html_path.exists()
        mock_tg.send_message.assert_not_called()

    def test_missing_tool_use_block_exits_nonzero_without_publishing(self, tmp_path):
        resp = Mock()
        resp.content = []
        resp.stop_reason = "end_turn"
        resp.usage = Mock(output_tokens=10)
        mock_tg, html_path = self._run_expecting_failure(tmp_path, resp)

        assert not html_path.exists()
        mock_tg.send_message.assert_not_called()

    def test_no_messages_is_not_a_failure_and_exits_zero(self, tmp_path):
        """A quiet news window is a legitimate empty result, not an error."""
        mock_tg, mock_ac = self._setup([])
        output = str(tmp_path / "out.html")

        with patch('digest.TelegramClient', return_value=mock_tg), \
             patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac), \
             patch('sys.argv', ['digest.py', '--output', output] + self._DATE_ARGS):
            asyncio.run(main())  # must not raise SystemExit

        assert not (tmp_path / "out.html").exists()
        mock_tg.send_message.assert_not_called()


# ---------------------------------------------------------------------------
# Operator alerting — pure helpers
# ---------------------------------------------------------------------------

class TestCoerceChatId:
    def test_numeric_id_becomes_int(self):
        assert _coerce_chat_id("123456789") == 123456789

    def test_negative_channel_id_becomes_int(self):
        assert _coerce_chat_id("-1001234567890") == -1001234567890

    def test_username_passed_through(self):
        assert _coerce_chat_id("@operator") == "@operator"

    def test_me_passed_through(self):
        assert _coerce_chat_id("me") == "me"

    def test_surrounding_whitespace_stripped(self):
        assert _coerce_chat_id("  42  ") == 42
        assert _coerce_chat_id("  me  ") == "me"

    def test_matches_target_channel_convention(self):
        # digest.py coerces TARGET_CHANNEL with the same isdigit()/lstrip('-') rule.
        for raw in ("-1001234567890", "42", "@chan", "me"):
            expected = int(raw) if raw.lstrip('-').isdigit() else raw
            assert _coerce_chat_id(raw) == expected


class TestFormatWindow:
    def test_start_and_end(self):
        w = format_window(datetime(2026, 8, 28, 4, 0, tzinfo=UTC),
                          datetime(2026, 8, 28, 16, 0, tzinfo=UTC))
        assert "2026-08-28 07:00" in w and "2026-08-28 19:00" in w and "Israel" in w

    def test_end_only(self):
        w = format_window(None, datetime(2026, 8, 28, 16, 0, tzinfo=UTC))
        assert w.startswith("up to") and "2026-08-28 19:00" in w

    def test_unknown(self):
        assert format_window(None, None) == "unknown window"


class TestCheckDigestHealth:
    SOURCE_MAP = {f"https://t.me/ch/{i}": {"text": "t", "media_type": None,
                                           "video_duration": None, "external_links": [],
                                           "time": "08:00", "ts": float(i)}
                  for i in range(1, 11)}

    # Same 10-message channel, but message #10 opens with an ad disclosure marker.
    SOURCE_MAP_WITH_AD = {
        **{k: v for k, v in SOURCE_MAP.items() if k != "https://t.me/ch/10"},
        "https://t.me/ch/10": {**SOURCE_MAP["https://t.me/ch/10"], "text": "°תוכן שיווקי מודעה"},
    }

    def _digest(self, covered_ids):
        return {"big_news": [{"headline": "h", "section": "conflict",
                              "links": [f"https://t.me/ch/{i}" for i in covered_ids]}],
                "minor_news": []}

    def test_full_coverage_has_no_issues(self):
        issues, cov = check_digest_health(self._digest(range(1, 11)), self.SOURCE_MAP)
        assert issues == []
        assert (cov["covered"], cov["total"]) == (10, 10)

    def test_one_missing_non_ad_message_flagged(self):
        issues, cov = check_digest_health(self._digest(range(1, 10)), self.SOURCE_MAP)
        assert len(issues) == 1
        assert "1" in issues[0] and "non-ad message" in issues[0]
        assert (cov["covered"], cov["total"]) == (9, 10)

    def test_multiple_missing_non_ad_messages_flagged(self):
        issues, _ = check_digest_health(self._digest([1, 2, 3]), self.SOURCE_MAP)
        assert len(issues) == 1
        assert "7" in issues[0] and "non-ad message" in issues[0]

    def test_missing_ad_message_not_flagged(self):
        # Message #10 is an ad and is the only one missing — should stay quiet.
        issues, cov = check_digest_health(self._digest(range(1, 10)), self.SOURCE_MAP_WITH_AD)
        assert issues == []
        assert cov["uncovered_ads"] == ["https://t.me/ch/10"]

    def test_empty_big_news_flagged_independently(self):
        # 100% coverage from minor_news alone, but no big_news at all.
        digest = {"big_news": [],
                  "minor_news": [{"headline": "m", "section": "world",
                                  "links": list(self.SOURCE_MAP)}]}
        issues, _ = check_digest_health(digest, self.SOURCE_MAP)
        assert len(issues) == 1
        assert "no big_news" in issues[0] and "10 source messages" in issues[0]

    def test_incident_shape_flags_both(self):
        # 2026-08-28: most messages missing and zero big_news.
        digest = {"big_news": [],
                  "minor_news": [{"headline": "m", "section": "world",
                                  "links": [f"https://t.me/ch/{i}" for i in range(1, 4)]}]}
        issues, _ = check_digest_health(digest, self.SOURCE_MAP)
        assert len(issues) == 2

    def test_empty_source_map_never_alerts(self):
        issues, cov = check_digest_health({"big_news": [], "minor_news": []}, {})
        assert issues == []
        assert cov["total"] == 0


def _post(text="", ts=0.0, media_type="photo"):
    return {"text": text, "media_type": media_type, "video_duration": None,
            "external_links": [], "time": "08:00", "ts": ts}


def _story(*ids, section="conflict"):
    return {"headline": "h", "section": section,
            "links": [f"https://t.me/ch/{i}" for i in ids]}


def _ch(**posts):
    """source_map for channel "ch": p1=_post(...) -> https://t.me/ch/1."""
    return {f"https://t.me/ch/{key[1:]}": post for key, post in posts.items()}


class TestAttachTextlessPosts:
    @staticmethod
    def _attach(source_map, *minor_news, big_news=()):
        digest = {"big_news": list(big_news), "minor_news": list(minor_news)}
        return attach_textless_posts(digest, source_map)

    @staticmethod
    def _ids(item):
        return [int(link.rsplit("/", 1)[1]) for link in item["links"]]

    def test_exactly_ten_minutes_after_joins_the_story(self):
        source_map = _ch(p1=_post("ידיעה"), p2=_post("#", ts=600.0))
        result = self._attach(source_map, big_news=[_story(1)])
        assert self._ids(result["big_news"][0]) == [1, 2]
        assert result["minor_news"] == []

    def test_just_over_ten_minutes_gets_its_own_line(self):
        source_map = _ch(p1=_post("ידיעה"), p2=_post(ts=601.0))
        result = self._attach(source_map, _story(1))
        assert self._ids(result["minor_news"][0]) == [1]
        assert result["minor_news"][1] == {
            "headline": "תמונה", "links": ["https://t.me/ch/2"],
            "section": "conflict", "source": "@ch", "time": "08:00",
        }

    def test_the_first_of_several_stories_gets_it(self):
        source_map = _ch(p1=_post("ידיעה"), p2=_post(ts=1.0))
        result = self._attach(source_map, _story(1), big_news=[_story(1)])
        assert self._ids(result["big_news"][0]) == [1, 2]
        assert self._ids(result["minor_news"][0]) == [1]

    def test_a_series_is_measured_from_the_post_with_text(self):
        source_map = _ch(p1=_post("ידיעה"), p2=_post(ts=300.0), p3=_post(ts=600.0),
                         p4=_post(ts=900.0))
        result = self._attach(source_map, _story(1))
        assert self._ids(result["minor_news"][0]) == [1, 2, 3]
        assert self._ids(result["minor_news"][1]) == [4]

    def test_never_to_a_later_post_or_across_channels(self):
        source_map = {**_ch(p2=_post(ts=500.0), p3=_post("מאוחר", ts=501.0)),
                      "https://t.me/other/1": _post("ידיעה", ts=499.0)}
        other = {"headline": "h", "section": "politics", "links": ["https://t.me/other/1"]}
        result = self._attach(source_map, other, _story(3))
        assert [i["links"] for i in result["minor_news"][:2]] == [
            ["https://t.me/other/1"], ["https://t.me/ch/3"]]
        assert self._ids(result["minor_news"][2]) == [2]

    def test_after_a_skipped_post_gets_its_own_line_and_the_post_stays_missing(self):
        source_map = _ch(p1=_post("ידיעה"), p2=_post(ts=60.0, media_type="video"))
        result = self._attach(source_map)
        assert [(i["headline"], self._ids(i), i["section"]) for i in result["minor_news"]] == [
            ("סרטון", [2], "world")]
        assert compute_coverage(result, source_map)["uncovered"] == ["https://t.me/ch/1"]

    @pytest.mark.parametrize("text,media_type,headline", [
        ("🔥🔥", None, "🔥🔥"),
        ("", "document", "קובץ"),
    ])
    def test_headline_without_photo_or_video(self, text, media_type, headline):
        result = self._attach(_ch(p1=_post(text, media_type=media_type)))
        assert [i["headline"] for i in result["minor_news"]] == [headline]

    def test_section_comes_from_the_closest_placed_post_and_never_deep(self):
        source_map = _ch(p1=_post("א", ts=0.0), p2=_post("ב", ts=5000.0),
                         p3=_post("ג", ts=5500.0), p4=_post(ts=6200.0))
        result = self._attach(source_map, _story(1, section="conflict"),
                              _story(2, section="politics"), _story(3, section="deep"))
        assert result["minor_news"][-1]["section"] == "politics"

    def test_photo_already_in_a_story_leaves_the_digest_unchanged(self):
        source_map = _ch(p1=_post("ידיעה"), p2=_post(ts=1.0))
        result = self._attach(source_map, _story(1, 2))
        assert (result["big_news"], result["minor_news"]) == ([], [_story(1, 2)])

    def test_input_digest_is_not_modified(self):
        digest = {"big_news": [_story(1)], "minor_news": []}
        attach_textless_posts(digest, _ch(p1=_post("ידיעה"), p2=_post(ts=1.0)))
        assert digest == {"big_news": [_story(1)], "minor_news": []}


class TestAlertFormatting:
    def test_failure_alert_has_type_message_and_window(self):
        err = ValueError("Your credit balance is too low")
        text = format_failure_alert(err, "2026-08-26 07:00 -> 19:00 Israel", stage="claude")
        assert "ValueError" in text
        assert "Your credit balance is too low" in text
        assert "2026-08-26 07:00" in text
        assert "claude" in text

    def test_failure_alert_accepts_plain_string(self):
        text = format_failure_alert("no tool_use block", "w")
        assert "no tool_use block" in text

    def test_failure_alert_truncates_long_error(self):
        text = format_failure_alert("x" * 5000, "w")
        assert len(text) < 700
        assert text.endswith("…")

    def test_health_alert_has_numbers_issues_and_url(self):
        cov = {"covered": 21, "total": 54, "per_channel": {}, "uncovered": []}
        text = format_health_alert(["33 non-ad messages missing from the digest"], cov,
                                   "2026-08-28 07:00 -> 19:00 Israel",
                                   "https://example.com/d.html")
        assert "21/54" in text and "39%" in text
        assert "https://example.com/d.html" in text
        assert "2026-08-28" in text

    def test_health_alert_without_url(self):
        cov = {"covered": 0, "total": 3, "per_channel": {}, "uncovered": []}
        text = format_health_alert(["no big_news stories despite 3 source messages"], cov, "w")
        assert "Page:" not in text

    def test_alerts_stay_phone_sized(self):
        cov = {"covered": 21, "total": 54, "per_channel": {}, "uncovered": []}
        text = format_health_alert(["a" * 60, "b" * 60], cov, "w", "https://example.com/d.html")
        assert len(text) < 500


# ---------------------------------------------------------------------------
# Alerts delivery (mocks Telethon at the network boundary)
# ---------------------------------------------------------------------------

class TestAlertContext:
    def test_window_defaults_to_unknown(self):
        assert AlertContext('123').window == "unknown window"

    def test_sender_failure_is_logged_and_swallowed(self, caplog):
        ctx = AlertContext('123', sender=InMemorySender(fail=1))
        with caplog.at_level('ERROR'):
            assert asyncio.run(alert_delivery_failed(ctx, "WhatsApp", "wa down")) is False
        assert "Failed to send operator alert" in caplog.text
        assert "send failed" in caplog.text
        assert "wa down" in caplog.text  # the alert we could not deliver is still logged


class TestSendAlert:
    @pytest.mark.parametrize('chat_id', [None, ''])
    def test_noop_when_chat_id_unset(self, chat_id):
        sender = InMemorySender()
        assert asyncio.run(send_alert(AlertContext(chat_id, sender=sender), "boom")) is False
        assert sender.sent == []

    def test_sends_plain_text_to_the_alert_chat(self):
        sender = InMemorySender()
        assert asyncio.run(send_alert(AlertContext('@op', sender=sender), "<boom>")) is True
        assert sender.sent == [('@op', "<boom>", None)]

    def test_without_a_sender_the_alert_is_only_logged(self, caplog):
        with caplog.at_level('ERROR'):
            assert asyncio.run(send_alert(AlertContext('@op'), "boom")) is False
        assert "BOT_TOKEN" in caplog.text
        assert "boom" in caplog.text


# ---------------------------------------------------------------------------
# main() alerting (mocks TelegramClient + Anthropic at the network boundary)
# ---------------------------------------------------------------------------

class TestMainStartup:
    def test_missing_setting_exits_before_any_run_or_alert(self, caplog):
        def real_loader(**kwargs):
            return load_config(environ={}, env_file=MISSING_ENV_FILE, **kwargs)
        with patch('digest.load_config', side_effect=real_loader), \
             patch('digest.TelegramClient') as tg, \
             patch('digest.alert_failed') as alert, \
             patch('sys.argv', ['digest.py', '--dry-run']):
            with caplog.at_level('ERROR'), pytest.raises(SystemExit) as exc:
                asyncio.run(main())
        assert exc.value.code == 1
        assert "Environment variable 'API_ID' is not set." in caplog.text
        tg.assert_not_called()
        alert.assert_not_called()


class TestMainPipelineAlerts:
    """Alerting behaviour of the full pipeline.

    Reuses TestMainPipeline's mock setup without re-running its tests. Every
    alert is recorded in ``self.sent`` by a fake sender injected into AlertContext, so
    the assertions see the exact text that would have been delivered. All runs
    use --dry-run unless a test says otherwise.
    """

    IN_WINDOW  = TestMainPipeline.IN_WINDOW
    _DATE_ARGS = TestMainPipeline._DATE_ARGS
    _setup     = TestMainPipeline._setup

    def _run(self, argv_extra, mock_tg, mock_ac, alert_chat_id='999', dry_run=True, send_error=None, config=None):
        self.sent = []
        test = self

        class Recorder(InMemorySender):
            """Records alerts apart from the digest post."""
            async def send(self, target, text, parse_mode=None):
                if target != alert_chat_id:
                    return await super().send(target, text, parse_mode)
                if send_error is not None:
                    raise send_error
                test.sent.append(text)

        self.bot = Recorder()

        argv = ['digest.py'] + (['--dry-run'] if dry_run else []) + argv_extra + self._DATE_ARGS
        with patch('digest.TelegramClient', return_value=mock_tg), \
             patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac), \
             patch('digest.BotSender', return_value=self.bot), \
             patch('digest.load_config', return_value=config or make_config(alert_chat_id=alert_chat_id)), \
             patch('sys.argv', argv):
            asyncio.run(main())

    @staticmethod
    def _link(msg_id):
        # make_config() uses channel_usernames=('testchannel',).
        return f"https://t.me/testchannel/{msg_id}"

    def _big_news(self, msg_ids):
        return [{"headline": "כותרת", "summary": "סיכום",
                 "links": [self._link(i) for i in msg_ids],
                 "section": "conflict", "source": "@testchannel", "time": "10:00"}]

    # -- feature off ------------------------------------------------------
    def test_no_alert_attempted_when_alert_chat_id_unset(self, tmp_path):
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101, 102)]
        mock_tg, mock_ac = self._setup(msgs, big_news=self._big_news([100]))  # 33% coverage
        self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac,
                  alert_chat_id=None)
        assert self.sent == []
        assert (tmp_path / "out.html").exists()

    def test_no_alert_when_run_fails_and_feature_is_off(self, tmp_path):
        mock_tg, mock_ac = self._setup([_tg_msg(100, text="x", dt=self.IN_WINDOW)])
        mock_ac.messages.stream = MagicMock(side_effect=RuntimeError("credit balance too low"))
        with pytest.raises(RuntimeError):
            self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac,
                      alert_chat_id=None)
        assert self.sent == []

    # -- failure triggers -------------------------------------------------
    def test_exception_during_run_alerts_and_reraises(self, tmp_path):
        mock_tg, mock_ac = self._setup([_tg_msg(100, text="x", dt=self.IN_WINDOW)])
        mock_ac.messages.stream = MagicMock(
            side_effect=RuntimeError("Your credit balance is too low"))

        with pytest.raises(RuntimeError):
            self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)

        assert len(self.sent) == 1
        text = self.sent[0]
        assert "FAILED" in text
        assert "RuntimeError" in text
        assert "Your credit balance is too low" in text
        assert "2026-05-13 11:00" in text  # window, in Israel local time
        assert not (tmp_path / "out.html").exists()

    def test_create_digest_returning_none_alerts(self, tmp_path):
        mock_tg, mock_ac = self._setup([_tg_msg(100, text="x", dt=self.IN_WINDOW)])
        truncated = Mock()
        truncated.stop_reason = "max_tokens"
        truncated.usage = Mock(output_tokens=64000)
        truncated.content = []
        mock_ac.messages.stream.return_value.__aenter__.return_value.get_final_message = \
            AsyncMock(return_value=truncated)

        with pytest.raises(SystemExit):
            self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)

        assert len(self.sent) == 1
        text = self.sent[0]
        assert "FAILED" in text and "max_tokens" in text
        assert not (tmp_path / "out.html").exists()

    def test_no_messages_fetched_alerts(self, tmp_path):
        mock_tg, mock_ac = self._setup([])
        self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)
        assert len(self.sent) == 1
        text = self.sent[0]
        assert "No digest published" in text
        assert "2026-05-13 11:00" in text

    # -- coverage triggers ------------------------------------------------
    def test_missing_non_ad_message_alerts(self, tmp_path):
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101, 102)]
        mock_tg, mock_ac = self._setup(msgs, big_news=self._big_news([100]))  # 2 of 3 missing
        output = str(tmp_path / "out.html")

        self._run(['--output', output], mock_tg, mock_ac)

        assert len(self.sent) == 1
        text = self.sent[0]
        assert "2" in text and "non-ad message" in text
        assert output in text  # page path is included
        assert (tmp_path / "out.html").exists()  # the digest still published

    def test_full_coverage_does_not_alert(self, tmp_path):
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101, 102)]
        mock_tg, mock_ac = self._setup(msgs, big_news=self._big_news([100, 101, 102]))
        self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)
        assert self.sent == []

    def test_missing_ad_message_does_not_alert(self, tmp_path):
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101)]
        msgs.append(_tg_msg(102, text="°תוכן שיווקי מודעה", dt=self.IN_WINDOW))
        mock_tg, mock_ac = self._setup(msgs, big_news=self._big_news([100, 101]))  # ad (102) uncovered
        self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)
        assert self.sent == []

    def test_empty_big_news_alerts_even_with_full_coverage(self, tmp_path):
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101, 102)]
        mock_tg, mock_ac = self._setup(msgs, big_news=[])
        resp = _anthropic_stub(
            big_news=[],
            minor_news=[{"headline": "m", "section": "world",
                         "links": [self._link(i) for i in (100, 101, 102)]}],
        )
        mock_ac.messages.stream.return_value.__aenter__.return_value.get_final_message = \
            AsyncMock(return_value=resp)

        self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)

        assert len(self.sent) == 1
        assert "no big_news" in self.sent[0]

    def test_unparseable_big_news_string_alerts(self, tmp_path):
        """The 2026-08-28 shape: model returns big_news as an unparseable string.

        Since #32, normalize_digest raises DigestParseError instead of silently
        substituting an empty list, so create_digest returns None and this takes
        the same generic FAILED path as test_create_digest_returning_none_alerts
        (see TestMainPipeline.test_unparseable_digest_exits_nonzero_without_publishing
        for the no-alert/exit-code assertions on this same scenario).
        """
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101, 102)]
        mock_tg, mock_ac = self._setup(msgs)
        block = Mock()
        block.type = "tool_use"
        block.input = {"date_range": "r", "big_news": "[{headline: broken", "minor_news": []}
        resp = Mock(content=[block], stop_reason="tool_use", usage=Mock(output_tokens=10))
        mock_ac.messages.stream.return_value.__aenter__.return_value.get_final_message = \
            AsyncMock(return_value=resp)

        with pytest.raises(SystemExit):
            self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)

        assert len(self.sent) == 1
        text = self.sent[0]
        assert "FAILED" in text
        assert not (tmp_path / "out.html").exists()

    # -- robustness -------------------------------------------------------
    def test_alert_send_failure_does_not_break_a_published_run(self, tmp_path, caplog):
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101, 102)]
        mock_tg, mock_ac = self._setup(msgs, big_news=self._big_news([100]))

        with caplog.at_level('ERROR'):
            self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac,
                      send_error=RuntimeError("chat not found"))

        assert "Failed to send operator alert" in caplog.text
        assert (tmp_path / "out.html").exists()  # digest still published

    def test_alert_send_failure_does_not_mask_original_error(self, tmp_path, caplog):
        mock_tg, mock_ac = self._setup([_tg_msg(100, text="x", dt=self.IN_WINDOW)])
        mock_ac.messages.stream = MagicMock(side_effect=RuntimeError("original failure"))

        with caplog.at_level('ERROR'):
            with pytest.raises(RuntimeError, match="original failure"):
                self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac,
                          send_error=RuntimeError("chat not found"))

        assert "Failed to send operator alert" in caplog.text


class TestMainPipelineTextlessPosts:
    IN_WINDOW  = TestMainPipeline.IN_WINDOW
    _DATE_ARGS = TestMainPipeline._DATE_ARGS
    _setup     = TestMainPipeline._setup
    _run       = TestMainPipelineAlerts._run
    _link      = staticmethod(TestMainPipelineAlerts._link)
    _big_news  = TestMainPipelineAlerts._big_news

    def test_a_digest_whose_only_gap_is_a_photo_does_not_alert(self, tmp_path):
        msgs = [_tg_msg(101, photo=True, dt=self.IN_WINDOW),
                _tg_msg(100, text="חדשות", dt=self.IN_WINDOW)]
        mock_tg, mock_ac = self._setup(msgs, big_news=self._big_news([100]))
        out = tmp_path / "out.html"
        self._run(['--output', str(out)], mock_tg, mock_ac)

        assert self.sent == []
        assert 'data-telegram-post="testchannel/101"' in out.read_text(encoding='utf-8')
        prompt = mock_ac.messages.stream.call_args.kwargs["messages"][0]["content"]
        assert "testchannel/101" not in prompt

    def test_a_window_with_only_photos_publishes_nothing(self, tmp_path):
        mock_tg, mock_ac = self._setup([_tg_msg(100, photo=True, dt=self.IN_WINDOW)])
        out = tmp_path / "out.html"
        self._run(['--output', str(out)], mock_tg, mock_ac)

        mock_ac.messages.stream.assert_not_called()
        assert not out.exists()
        assert len(self.sent) == 1 and "No digest published" in self.sent[0]


# ---------------------------------------------------------------------------
# Alert wording — golden strings. Pin the exact text of every operator alert so
# the alerts consolidation can't change a byte of what the operator reads.
# ---------------------------------------------------------------------------

class TestAlertWordingGolden:
    """Each operator alert's exact text, produced by the real pipeline call site.

    Window is 2026-05-13 08:00-12:00 UTC == 11:00-15:00 Israel (IDT).
    """

    WINDOW = "2026-05-13 11:00 -> 2026-05-13 15:00 Israel"
    IN_WINDOW = TestMainPipelineAlerts.IN_WINDOW
    _DATE_ARGS = TestMainPipelineAlerts._DATE_ARGS
    _setup = TestMainPipelineAlerts._setup
    _run = TestMainPipelineAlerts._run
    _link = staticmethod(TestMainPipelineAlerts._link)
    _big_news = TestMainPipelineAlerts._big_news

    def test_failure_alert_from_exception(self, tmp_path):
        mock_tg, mock_ac = self._setup([_tg_msg(100, text="x", dt=self.IN_WINDOW)])
        mock_ac.messages.stream = MagicMock(
            side_effect=RuntimeError("Your credit balance is too low"))
        with pytest.raises(RuntimeError):
            self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)
        assert self.sent == [
            "🚨 Digest run FAILED — nothing was published.\n"
            f"Window: {self.WINDOW}\n"
            "Error: RuntimeError: Your credit balance is too low"
        ]

    def test_failure_alert_from_create_digest_returning_none(self, tmp_path):
        mock_tg, mock_ac = self._setup([_tg_msg(100, text="x", dt=self.IN_WINDOW)])
        truncated = Mock()
        truncated.stop_reason = "max_tokens"
        truncated.usage = Mock(output_tokens=64000)
        truncated.content = []
        mock_ac.messages.stream.return_value.__aenter__.return_value.get_final_message = \
            AsyncMock(return_value=truncated)
        with pytest.raises(SystemExit):
            self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)
        assert self.sent == [
            "🚨 Digest run FAILED — nothing was published.\n"
            f"Window: {self.WINDOW}\n"
            "Stage: claude\n"
            "Error: create_digest() returned no digest — output truncated at max_tokens, "
            "or no tool_use block came back. See the run log."
        ]

    def test_no_messages_alert(self, tmp_path):
        mock_tg, mock_ac = self._setup([])
        self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac)
        assert self.sent == [
            "⚠️ No digest published.\n"
            f"Window: {self.WINDOW}\n"
            "No messages were fetched from any channel — quiet window, or a broken fetch."
        ]

    def test_unhealthy_alert(self, tmp_path):
        output = str(tmp_path / "out.html")
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101, 102)]
        mock_tg, mock_ac = self._setup(msgs, big_news=self._big_news([100]))  # 2 of 3 missing
        self._run(['--output', output], mock_tg, mock_ac)
        assert self.sent == [
            "⚠️ Digest published but looks wrong.\n"
            f"Window: {self.WINDOW}\n"
            "Coverage: 1/3 (33%)\n"
            "• 2 non-ad messages missing from the digest\n"
            f"Page: {output}"
        ]

    def test_delivery_failure_alert(self, tmp_path):
        msgs = [_tg_msg(i, text="חדשות", dt=self.IN_WINDOW) for i in (100, 101, 102)]
        mock_tg, mock_ac = self._setup(msgs, big_news=self._big_news([100, 101, 102]))  # full coverage
        config = make_config(alert_chat_id='999', whatsapp_channel_jid='1@newsletter')
        with patch('digest.send_whatsapp', AsyncMock(return_value="WhatsApp send timed out after 120s")):
            self._run(['--output', str(tmp_path / "out.html")], mock_tg, mock_ac, dry_run=False,
                      config=config)
        assert self.sent == [
            "⚠️ WhatsApp delivery failed.\n"
            "WhatsApp send timed out after 120s"
        ]


# ---------------------------------------------------------------------------
# Digest delivery: two destinations, one failure rule
# ---------------------------------------------------------------------------

class TestDelivery:
    JID = '1@newsletter'
    _setup = TestMainPipeline._setup

    def _run(self, tmp_path, *, whatsapp=(None,), jid=JID):
        """A full, sending run. ``whatsapp`` is what successive WhatsApp attempts return."""
        msg = _tg_msg(100, text="חדשות", dt=TestMainPipeline.IN_WINDOW)
        self.user, mock_ac = self._setup([msg], big_news=[{
            "headline": "כותרת", "summary": "סיכום", "links": ["https://t.me/testchannel/100"],
            "section": "conflict", "source": "@testchannel", "time": "10:00",
        }])
        self.whatsapp = AsyncMock(side_effect=list(whatsapp))
        argv = ['digest.py', '--output', str(tmp_path / "out.html")] + TestMainPipeline._DATE_ARGS
        config = make_config(alert_chat_id='999', whatsapp_channel_jid=jid)
        with patch('digest.TelegramClient', return_value=self.user), \
             patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac), \
             patch('digest.send_whatsapp', self.whatsapp), \
             patch('digest.load_config', return_value=config), \
             patch('sys.argv', argv):
            asyncio.run(main())

    @staticmethod
    def _posts(bot):
        return [s for s in bot.sent if s[0] == '-1001234567890']

    @staticmethod
    def _alerts(bot):
        return [text for target, text, _ in bot.sent if target == '999']

    def test_digest_is_posted_by_the_bot_and_never_by_the_user_session(self, tmp_path, bot):
        bot.close = AsyncMock()
        self._run(tmp_path)
        [(_, text, parse_mode)] = self._posts(bot)
        assert parse_mode == 'html' and "כותרת" in text
        assert self._alerts(bot) == []
        self.user.send_message.assert_not_called()
        self.whatsapp.assert_awaited_once()
        bot.close.assert_awaited_once()

    def test_whatsapp_is_skipped_when_no_channel_is_configured(self, tmp_path, bot):
        self._run(tmp_path, jid=None)
        assert len(self._posts(bot)) == 1
        self.whatsapp.assert_not_called()

    def test_telegram_is_retried_once(self, tmp_path, bot):
        bot.fail = 1
        self._run(tmp_path)
        assert len(self._posts(bot)) == 1
        assert self._alerts(bot) == []

    def test_whatsapp_is_retried_once(self, tmp_path, bot):
        self._run(tmp_path, whatsapp=("Timed Out", None))
        assert self.whatsapp.await_count == 2
        assert self._alerts(bot) == []

    def test_telegram_failing_twice_alerts_and_whatsapp_still_gets_the_digest(self, tmp_path, bot):
        bot.fail = 2
        self._run(tmp_path)
        assert self._posts(bot) == []
        assert self._alerts(bot) == ["⚠️ Telegram delivery failed.\nRuntimeError: send failed"]
        self.whatsapp.assert_awaited_once()

    def test_whatsapp_failing_twice_alerts_and_telegram_still_gets_the_digest(self, tmp_path, bot):
        self._run(tmp_path, whatsapp=("Timed Out", "Timed Out"))
        assert len(self._posts(bot)) == 1
        assert self._alerts(bot) == ["⚠️ WhatsApp delivery failed.\nTimed Out"]

    @pytest.mark.parametrize('jid,whatsapp,named', [
        (None, (), ["Telegram"]),
        (JID, ("Timed Out", "Timed Out"), ["Telegram", "WhatsApp"]),
    ])
    def test_every_destination_failing_fails_the_run_with_one_alert(self, tmp_path, bot, jid, whatsapp, named):
        bot.fail = 2
        with pytest.raises(RuntimeError, match="every destination"):
            self._run(tmp_path, jid=jid, whatsapp=whatsapp)
        [alert] = self._alerts(bot)
        assert "FAILED" in alert
        assert all(name in alert for name in named)


class TestBotTokenAtStartup:
    """main() with the real loader and no BOT_TOKEN."""

    _setup = TestMainPipeline._setup

    def _run(self, argv):
        environ = {k: v for k, v in REQUIRED_ENV.items() if k != 'BOT_TOKEN'}

        def real_loader(**kwargs):
            return load_config(environ=environ, env_file=MISSING_ENV_FILE, **kwargs)
        self.user, mock_ac = self._setup([])
        with patch('digest.load_config', side_effect=real_loader), \
             patch('digest.TelegramClient', return_value=self.user) as tg, \
             patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac), \
             patch('digest.BotSender') as bot_sender, \
             patch('sys.argv', ['digest.py'] + argv):
            asyncio.run(main())
        bot_sender.assert_not_called()
        return tg

    def test_a_sending_run_stops_before_reading_anything(self, caplog):
        with caplog.at_level('ERROR'), pytest.raises(SystemExit) as exc:
            self._run([])
        assert exc.value.code == 1
        assert "BOT_TOKEN is required" in caplog.text

    def test_dry_run_is_exempt(self):
        self._run(['--dry-run']).assert_called_once()


# ---------------------------------------------------------------------------
# Previous / next digest navigation (#56)
# ---------------------------------------------------------------------------

def _publish(directory, stamp, body="<p>x</p>"):
    """A published page, named the way run_digest() names it."""
    page = directory / f"digest-{stamp}.html"
    page.write_text(
        f"<html><body>\n<header>\n<h1>t</h1>\n</header>\n<main>\n{body}\n</main>\n</body></html>",
        encoding="utf-8",
    )
    return page


def _nav_links(page):
    """(href, visible text) of every navigation link on the page, in document order."""
    return [
        (href, re.sub(r"<[^>]+>", " ", inner).strip())
        for href, inner in re.findall(
            r'<a class="(?:prev|next)" href="([^"]+)">(.*?)</a>', page.read_text(encoding="utf-8")
        )
    ]


class TestDigestNav:

    def test_ordinary_page_links_both_neighbours_at_top_and_bottom(self, tmp_path):
        _publish(tmp_path, "2026-12-30-0700")
        page = _publish(tmp_path, "2026-12-30-1900")
        _publish(tmp_path, "2026-12-31-0700")

        refresh_nav(tmp_path)

        links = [
            ("digest-2026-12-30-0700.html", "→ העדכון הקודם 30.12, בוקר"),
            ("digest-2026-12-31-0700.html", "העדכון הבא ← 31.12, בוקר"),
        ]
        assert _nav_links(page) == links * 2
        text = page.read_text(encoding="utf-8")
        top = text.index("</header>") < text.index("<nav") < text.index("<main>")
        assert top and text.rindex("<nav") > text.index("</main>")

    def test_newest_links_to_the_archive_instead_of_next(self, tmp_path):
        _publish(tmp_path, "2026-12-30-1900")
        newest = _publish(tmp_path, "2026-12-31-0700")

        refresh_nav(tmp_path)

        assert _nav_links(newest)[:2] == [
            ("digest-2026-12-30-1900.html", "→ העדכון הקודם 30.12, ערב"),
            ("/archive/", "לארכיון כל העדכונים"),
        ]

    def test_oldest_has_no_previous(self, tmp_path):
        oldest = _publish(tmp_path, "2026-12-30-1900")
        _publish(tmp_path, "2026-12-31-0700")

        refresh_nav(tmp_path)

        assert _nav_links(oldest) == [("digest-2026-12-31-0700.html", "העדכון הבא ← 31.12, בוקר")] * 2

    def test_only_page_has_just_the_archive_link(self, tmp_path):
        page = _publish(tmp_path, "2026-12-31-0700")

        refresh_nav(tmp_path)

        assert _nav_links(page) == [("/archive/", "לארכיון כל העדכונים")] * 2

    def test_links_skip_gaps_and_files_that_are_not_digests(self, tmp_path):
        first = _publish(tmp_path, "2026-12-01-0700")
        _publish(tmp_path, "2026-12-09-1900")
        (tmp_path / "latest.html").symlink_to("digest-2026-12-09-1900.html")
        (tmp_path / "apartments.html").write_text("<header></header><main></main>")

        refresh_nav(tmp_path)

        assert _nav_links(first)[0][0] == "digest-2026-12-09-1900.html"
        assert (tmp_path / "apartments.html").read_text() == "<header></header><main></main>"
        assert (tmp_path / "latest.html").is_symlink()

    def test_publishing_a_new_digest_turns_the_archive_link_into_next(self, tmp_path):
        previous = _publish(tmp_path, "2026-12-30-1900")
        refresh_nav(tmp_path)
        _publish(tmp_path, "2026-12-31-0700")

        refresh_nav(tmp_path)

        assert [href for href, _ in _nav_links(previous)] == ["digest-2026-12-31-0700.html"] * 2

    def test_second_refresh_changes_nothing(self, tmp_path):
        pages = [_publish(tmp_path, "2026-12-30-1900"), _publish(tmp_path, "2026-12-31-0700")]
        refresh_nav(tmp_path)
        before = [(p.read_bytes(), p.stat().st_ino) for p in pages]

        refresh_nav(tmp_path)

        assert [(p.read_bytes(), p.stat().st_ino) for p in pages] == before

    def test_only_the_block_is_added_and_permissions_and_mtime_are_kept(self, tmp_path):
        page = _publish(tmp_path, "2026-12-30-1900")
        original = page.read_bytes().replace(b"\n", b"\r\n")
        page.write_bytes(original)
        page.chmod(0o640)
        os.utime(page, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))

        refresh_nav(tmp_path)

        block = rb"\n<!-- digest-nav:start -->.*?<!-- digest-nav:end -->"
        assert re.sub(block, b"", page.read_bytes(), flags=re.S) == original
        assert page.stat().st_mode & 0o777 == 0o640
        assert page.stat().st_mtime_ns == 1_700_000_000_123_456_789
        assert list(tmp_path.iterdir()) == [page]

    @pytest.mark.parametrize("content", [
        "<html><body>no landmarks</body></html>",
        "<header></header><header></header><main></main>",
        "<header></header><main></main></main>",
        "<header></header><!-- digest-nav:start --><main></main>",
    ])
    def test_page_with_unexpected_structure_is_left_alone(self, tmp_path, caplog, content):
        odd = tmp_path / "digest-2026-12-30-1900.html"
        odd.write_text(content)
        good = _publish(tmp_path, "2026-12-31-0700")

        refresh_nav(tmp_path)

        assert odd.read_text() == content
        assert odd.name in caplog.text
        assert _nav_links(good)

    def test_digest_added_between_two_updates_both_neighbours(self, tmp_path):
        older = _publish(tmp_path, "2026-12-30-0700")
        newer = _publish(tmp_path, "2026-12-31-0700")
        far = _publish(tmp_path, "2026-12-29-0700")
        refresh_nav(tmp_path)
        far_before = far.read_bytes()
        _publish(tmp_path, "2026-12-30-1900")

        refresh_nav(tmp_path, around="digest-2026-12-30-1900.html")

        assert _nav_links(older)[1][0] == "digest-2026-12-30-1900.html"
        assert _nav_links(newer)[0][0] == "digest-2026-12-30-1900.html"
        assert len(_nav_links(tmp_path / "digest-2026-12-30-1900.html")) == 4
        assert far.read_bytes() == far_before


class TestDigestNavInPipeline:
    """main() keeps the published pages linked."""

    IN_WINDOW  = TestMainPipeline.IN_WINDOW
    _DATE_ARGS = TestMainPipeline._DATE_ARGS
    _setup     = TestMainPipeline._setup
    PAGE       = "digest-2026-05-13-1500.html"  # --enddate 12:00 UTC is 15:00 in Israel

    def _run(self, tmp_path, argv):
        mock_tg, mock_ac = self._setup([_tg_msg(100, text="חדשות", dt=self.IN_WINDOW)])
        with patch('digest.TelegramClient', return_value=mock_tg) as tg, \
             patch('digest.anthropic.AsyncAnthropic', return_value=mock_ac) as ac, \
             patch('digest.load_config', return_value=make_config(html_output_dir=str(tmp_path))), \
             patch('sys.argv', ['digest.py'] + argv):
            asyncio.run(main())
        return tg, ac

    def test_new_digest_is_linked_both_ways_before_it_is_sent(self, tmp_path, bot):
        previous = _publish(tmp_path, "2026-05-12-1900")
        linked_when_sent = []
        send = bot.send

        async def spy(*args, **kwargs):
            linked_when_sent.append((_nav_links(tmp_path / self.PAGE), _nav_links(previous)))
            await send(*args, **kwargs)
        bot.send = spy

        self._run(tmp_path, self._DATE_ARGS)

        [(new_links, previous_links)] = linked_when_sent
        assert new_links[0][0] == previous.name
        assert previous_links[0][0] == self.PAGE

    def test_failed_refresh_still_sends_the_digest(self, tmp_path, bot, caplog):
        with patch('digest.refresh_nav', side_effect=OSError("disk full")):
            self._run(tmp_path, self._DATE_ARGS)

        assert len(bot.sent) == 1
        assert "disk full" in caplog.text

    def test_output_path_leaves_the_published_pages_alone(self, tmp_path):
        previous = _publish(tmp_path, "2026-05-12-1900")
        original = previous.read_bytes()
        output = tmp_path / "out.html"

        self._run(tmp_path, ['--dry-run', '--output', str(output)] + self._DATE_ARGS)

        assert previous.read_bytes() == original
        assert "digest-nav" not in output.read_text()

    def test_refresh_nav_flag_refreshes_every_page_and_contacts_nothing(self, tmp_path, bot):
        pages = [_publish(tmp_path, f"2026-12-{day}-0700") for day in (10, 11, 12, 13)]

        tg, ac = self._run(tmp_path, ['--refresh-nav'])

        assert all(_nav_links(page) for page in pages)
        tg.assert_not_called()
        ac.assert_not_called()
        assert bot.sent == []

#!/usr/bin/env python
# -*- coding: utf-8 -*-

########################################################################
# finance/config.py: Settings loader for finance
#
#  Description:
#  Resolve every operational value the pipeline needs: where data is
#  read and written, where models are kept, which stock list is used,
#  how charts are drawn and how a report is delivered.
#
#  This is the only module in the package that reads the environment.
#  Everything below the entry points receives a Settings instance, so
#  that a calculation never depends on how the process was started and
#  a test never has to set a variable to exercise one.
#
#  Precedence is command line, then environment, then configuration
#  file, then default. A value that cannot be used is refused here,
#  before any work begins, because this pipeline runs unattended. Rejecting
#  an invalid setting at 18:10 is less costly than writing an incorrect
#  file at 18:11.
#
#  The J-Quants API key is the one setting that is read from the
#  environment only. It is deliberately not accepted from the YAML file:
#  a careless `git add` could stage a credential stored next to the code
#  for accidental publication. There is no reason to allow that when
#  environment variables already work. It is held in
#  a field excluded from the dataclass repr, so that logging a Settings
#  cannot disclose it.
#
#  The plan window -- how far back the subscribed J-Quants plan keeps
#  data and how far behind today its newest row is -- is a setting
#  rather than a constant scattered through the code. It is a published
#  property of the plan that can change, and the pipeline needs exactly
#  one place to change it in.
#
#  Author: id774 (More info: https://id774.net)
#  Source Code: https://github.com/id774/finance
#  License: The GPL version 3, or LGPL version 3 (Dual License).
#  Contact: idnanashi@gmail.com
#
#  Environment Variables:
#  - JQUANTS_API_KEY: The J-Quants API key. Required for any run that
#      fetches. Read from the
#      environment only, never from the configuration file. The name
#      matches the one the official J-Quants client reads, so a host
#      that already exports it needs nothing added.
#  - FINANCE_CONFIG: Path of the YAML configuration file. Optional. When
#      set, it names an explicit file that must exist and parse as YAML.
#      Unset, the implicit ./config.yml is used and may be absent.
#  - FINANCE_DATA_DIR: Directory holding generated files. Defaults to
#      ./data.
#  - FINANCE_HISTORY_DIR: Directory holding dated summary copies.
#      Defaults to <data_dir>/history.
#  - FINANCE_MODEL_DIR: Directory holding pickled models. Defaults to
#      ./clf.
#  - FINANCE_STOCK_LIST: Default stock list file name, resolved against
#      the data directory. Defaults to stocks.txt.
#  - FINANCE_START_DATE: Earliest date fetched for a stock, as
#      YYYY-MM-DD. Empty by default, which means the earliest date the
#      plan window offers. A date before that is raised to it.
#  - FINANCE_JQUANTS_BASE_URL: Base URL of the API. Defaults to the
#      published v2 endpoint.
#  - FINANCE_JQUANTS_TIMEOUT: Seconds one HTTP request may take.
#  - FINANCE_JQUANTS_MAX_RETRIES: Maximum attempts for a throttled or
#      failed request.
#  - FINANCE_JQUANTS_REQUEST_INTERVAL: Minimum seconds between two
#      requests.
#  - FINANCE_JQUANTS_DELAY_DAYS: How many days behind today the newest
#      row of the plan is.
#  - FINANCE_JQUANTS_RETENTION_DAYS: How far back from that newest row
#      the plan keeps data.
#  - FINANCE_FONT_PATH: TrueType font used for the Japanese chart
#      caption. Defaults to the Debian Japanese Gothic path.
#  - FINANCE_LOG_LEVEL: Logging level name. Defaults to INFO.
#  - FINANCE_MAIL_ENABLED: Whether a report may be mailed. Defaults to
#      false.
#  - FINANCE_MAIL_HOST / FINANCE_MAIL_PORT: SMTP endpoint. Default
#      localhost and 25.
#  - FINANCE_MAIL_FROM / FINANCE_MAIL_TO: Sender and recipient. Both
#      required when mail is enabled.
#  - FINANCE_MAIL_HOSTNAME_SUFFIX: Only send when the host name ends
#      with this suffix. Empty disables the check.
#
#  Requirements:
#  - Python Version: 3.11 or later
#  - PyYAML
#
#  Version History:
#  v1.2 2026-09-12
#       Reject invalid config sources and ranges; track explicit history paths.
#  v1.1 2026-09-09
#       Reject malformed sections, booleans, log levels and mail ports at load.
#  v1.0 2026-08-14
#       Initial release.
#
########################################################################

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from finance.errors import ConfigurationError

ENV_PREFIX = "FINANCE_"

# Read without the prefix above, because this is the name the official
# J-Quants client uses and a host that already exports it should not
# have to export it twice.
API_KEY_ENV = "JQUANTS_API_KEY"

DEFAULT_STOCK_LIST = "stocks.txt"
DEFAULT_FONT_PATH = "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf"

# The published v2 endpoint. v1, with its refresh token exchange, was
# withdrawn on 1 June 2026 and is not supported here.
DEFAULT_BASE_URL = "https://api.jquants.com/v2"

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_REQUEST_INTERVAL = 1.0

# Runtime defaults for the configured publication and retention window.
# They are settings rather than fixed service facts because provider terms
# can change. Current plan terms belong to the official J-Quants
# documentation. These values are only the defaults this program uses.
DEFAULT_DELAY_DAYS = 84
DEFAULT_RETENTION_DAYS = 730

# The shortest retention window that still fits the longest indicator
# lookback. finance.indicators.SMA_PERIODS currently tops out at 200, and
# this repository's own approximation of trading days in a calendar window
# is calendar days * 5 / 7. The value 281 is the smallest integer for which
# 200 < 281 / 7 * 5. This module does not import finance.indicators, so the
# derivation is recorded here and pinned by test/test_plan_window.py rather
# than computed at import time.
MIN_RETENTION_DAYS = 281

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MailSettings:
    """ Where a generated report is delivered, and whether it may be. """

    enabled: bool = False
    host: str = "localhost"
    port: int = 25
    sender: str = ""
    recipient: str = ""
    hostname_suffix: str = ""

    def permits(self, hostname: str) -> bool:
        """
        Report whether a report may be sent from this host.

        The suffix check preserves the guard of the Ruby script this
        replaced, which refused to send from anywhere but the operator's
        own domain so that a copy of the tree on a laptop could not mail
        anyone.
        """
        if not self.enabled:
            return False
        if not self.hostname_suffix:
            return True
        return hostname.endswith(self.hostname_suffix)


@dataclass(frozen=True)
class JQuantsSettings:
    """
    How the J-Quants API is reached, and what its plan publishes.

    api_key is excluded from the repr so that logging or reporting a
    Settings cannot disclose it. Nothing in this package prints the
    field, and has_api_key() is what the rest of the code asks instead.
    """

    api_key: str = field(default="", repr=False)
    base_url: str = DEFAULT_BASE_URL
    timeout: float = DEFAULT_TIMEOUT
    max_retries: int = DEFAULT_MAX_RETRIES
    request_interval: float = DEFAULT_REQUEST_INTERVAL
    delay_days: int = DEFAULT_DELAY_DAYS
    retention_days: int = DEFAULT_RETENTION_DAYS

    def has_api_key(self) -> bool:
        """ Report whether a key is configured, without revealing it. """
        return bool(self.api_key)

    def latest_available(self, today: date) -> date:
        """
        Return the newest date the plan publishes as of the given day.

        The configured delay is applied to today. The pipeline stops at
        that date rather than requesting a window outside the configured
        publication window.
        """
        return today - timedelta(days=self.delay_days)

    def earliest_available(self, today: date) -> date:
        """ Return the oldest date the plan still keeps as of that day. """
        return self.latest_available(today) - timedelta(days=self.retention_days)


@dataclass(frozen=True)
class Settings:
    """ Every operational value the pipeline needs, resolved once. """

    data_dir: Path
    history_dir: Path
    model_dir: Path
    stock_list: str = DEFAULT_STOCK_LIST
    start_date: str = ""
    font_path: str = DEFAULT_FONT_PATH
    log_level: str = "INFO"
    mail: MailSettings = field(default_factory=MailSettings)
    jquants: JQuantsSettings = field(default_factory=JQuantsSettings)

    # Not a config key or CLI option. Records whether history_dir came from
    # an explicit FINANCE_HISTORY_DIR or paths.history_dir rather than being
    # derived from data_dir, so that --data-dir can preserve an explicit
    # value even when it happens to equal the derived default.
    _history_dir_explicit: bool = field(default=False, repr=False, compare=False)

    def data_file(self, name: str) -> Path:
        """ Return the path of a generated file inside the data directory. """
        return self.data_dir / name

    def history_file(self, name: str) -> Path:
        """ Return the path of a dated copy inside the history directory. """
        return self.history_dir / name

    def model_file(self, name: str) -> Path:
        """ Return the path of a pickled model inside the model directory. """
        return self.model_dir / name

    def start_date_as_date(self) -> date | None:
        """
        Return the configured start date, or None when none was given.

        Raises:
            ConfigurationError: A start date was given but is not a
                YYYY-MM-DD date.
        """
        if not self.start_date:
            return None
        return _parse_date(self.start_date, "start_date")

    def fetch_window(self, today: date) -> tuple[date, date]:
        """
        Return the date range a fetch on the given day may ask for.

        The end is the newest date the configured plan window permits.
        The start is the configured start date, raised to the oldest
        date that window keeps. A start date earlier than the window is
        not an error. It is clamped to the window and the change is
        recorded in the log.
        """
        end = self.jquants.latest_available(today)
        earliest = self.jquants.earliest_available(today)
        configured = self.start_date_as_date()
        if configured is None:
            return earliest, end
        if configured < earliest:
            logger.info(
                "The start date %s is older than the plan window, so the run will use %s.",
                configured,
                earliest,
            )
            return earliest, end
        return configured, end


def _env(name: str) -> str | None:
    """ Read an application environment variable, treating blank as unset. """
    value = os.environ.get(ENV_PREFIX + name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _load_file(path: Path) -> dict[str, Any]:
    """
    Load a YAML configuration file, returning an empty mapping when absent.

    Raises:
        ConfigurationError: The file exists but could not be read, is not
            valid YAML, or is not a mapping at the top level.
    """
    if not path.is_file():
        return {}
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML is a declared dependency
        raise ConfigurationError("PyYAML is required to read {0}".format(path)) from exc
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        raise ConfigurationError("Configuration file is not valid YAML: {0}".format(path)) from exc
    except (OSError, ValueError) as exc:
        raise ConfigurationError("Configuration file could not be read: {0}".format(path)) from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigurationError("Configuration file is not a mapping: {0}".format(path))
    return loaded


def _section(config: dict[str, Any], name: str) -> dict[str, Any]:
    """ Return a mapping section of the configuration. """
    if name not in config:
        return {}
    section = config[name]
    if not isinstance(section, dict):
        raise ConfigurationError(
            "Configuration section {0} must be a mapping".format(name)
        )
    return section


def _first(*values: Any) -> Any:
    """ Return the first value that is neither None nor an empty string. """
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _as_bool(value: Any, name: str) -> bool:
    """ Interpret a configuration value as a boolean, or raise an error if it is invalid. """
    if isinstance(value, bool):
        return value
    candidate = str(value).strip().lower()
    if candidate in {"1", "true", "yes", "on"}:
        return True
    if candidate in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError("{0} must be a boolean, got {1!r}".format(name, value))


def _as_int(value: Any, name: str) -> int:
    """ Interpret a configuration value as an integer, or raise an error if it is invalid. """
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("{0} must be an integer, got {1!r}".format(name, value)) from exc


def _as_float(value: Any, name: str) -> float:
    """ Interpret a configuration value as a number, or raise an error if it is invalid. """
    try:
        return float(str(value))
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("{0} must be a number, got {1!r}".format(name, value)) from exc


def _as_positive_int(value: Any, name: str) -> int:
    """ Interpret a configuration value as an integer above zero. """
    number = _as_int(value, name)
    if number <= 0:
        raise ConfigurationError("{0} must be greater than zero, got {1}".format(name, number))
    return number


def _as_retention_days(value: Any, name: str) -> int:
    """
    Interpret a configuration value as a retention window of at least
    MIN_RETENTION_DAYS days.

    A window shorter than that cannot hold the longest indicator lookback
    this repository currently requires. See MIN_RETENTION_DAYS.
    """
    number = _as_positive_int(value, name)
    if number < MIN_RETENTION_DAYS:
        raise ConfigurationError(
            "{0} must be at least {1} days, got {2}".format(name, MIN_RETENTION_DAYS, number)
        )
    return number


def _as_positive_float(value: Any, name: str) -> float:
    """
    Interpret a configuration value as a finite number above zero.

    nan and +/-inf are rejected: a naive comparison against zero lets both
    through, since neither satisfies "not greater than zero".
    """
    number = _as_float(value, name)
    if not math.isfinite(number) or number <= 0:
        raise ConfigurationError(
            "{0} must be a finite number greater than zero, got {1}".format(name, number)
        )
    return number


def _as_non_negative(value: Any, name: str) -> float:
    """
    Interpret a configuration value as a finite number of zero or more.

    nan and +/-inf are rejected. See _as_positive_float.
    """
    number = _as_float(value, name)
    if not math.isfinite(number) or number < 0:
        raise ConfigurationError(
            "{0} must be a finite number that is not negative, got {1}".format(name, number)
        )
    return number


def _as_non_negative_int(value: Any, name: str) -> int:
    """ Interpret a configuration value as an integer of zero or more. """
    number = _as_int(value, name)
    if number < 0:
        raise ConfigurationError("{0} must not be negative, got {1}".format(name, number))
    return number


def _as_port(value: Any, name: str) -> int:
    """ Interpret a configuration value as a TCP port, or raise an error if it is invalid. """
    number = _as_int(value, name)
    if not 1 <= number <= 65535:
        raise ConfigurationError(
            "{0} must be between 1 and 65535, got {1}".format(name, number)
        )
    return number


def validate_log_level(value: Any) -> str:
    """
    Return a logging level name, or raise an error if the name is unknown.

    Shared with finance.cli so that the command-line --log-level override
    is held to the same rule as an environment or configuration-file value.
    """
    candidate = str(value)
    if candidate.upper() not in logging.getLevelNamesMapping():
        raise ConfigurationError(
            "log level must be a standard logging level name, got {0!r}".format(value)
        )
    return candidate


def _parse_date(value: str, name: str) -> date:
    """ Parse a YYYY-MM-DD setting, or raise an error if it is invalid. """
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ConfigurationError(
            "{0} must be formatted as YYYY-MM-DD, got {1!r}".format(name, value)
        ) from exc


def _resolve(value: Any) -> Path:
    """ Expand a path setting to an absolute path. """
    return Path(os.path.expanduser(str(value))).resolve()


def _resolve_config_path(config_file: str | os.PathLike[str] | None) -> Path:
    """
    Decide which configuration file to read.

    An explicit source -- the config_file argument, or failing that a
    non-blank FINANCE_CONFIG -- must name a regular file that exists. With
    neither, the implicit ./config.yml is used and may be absent, which is
    read as an empty configuration.

    Raises:
        ConfigurationError: An explicit source was given but is not a
            regular file.
    """
    if config_file is not None:
        path = Path(config_file)
        if not path.is_file():
            raise ConfigurationError("Configuration file does not exist: {0}".format(config_file))
        return path
    env_value = _env("CONFIG")
    if env_value is not None:
        path = Path(env_value)
        if not path.is_file():
            raise ConfigurationError("Configuration file does not exist: {0}".format(env_value))
        return path
    return Path("config.yml")


def load_settings(config_file: str | os.PathLike[str] | None = None) -> Settings:
    """
    Resolve settings from the environment and the configuration file.

    Args:
        config_file: Explicit path of a YAML file. When omitted, a
            non-blank FINANCE_CONFIG is used instead. Either one must name
            a file that exists and parses as YAML. With neither given, the
            implicit ./config.yml is read and may be absent, in which case
            defaults are used.

    Returns:
        A validated Settings instance.

    Raises:
        ConfigurationError: A value is present but cannot be used.
    """
    path = _resolve_config_path(config_file)
    config = _load_file(path)

    paths = _section(config, "paths")
    pipeline = _section(config, "pipeline")
    charts = _section(config, "charts")
    logging_section = _section(config, "logging")
    mail_section = _section(config, "mail")
    jquants_section = _section(config, "jquants")

    data_dir = _resolve(_first(_env("DATA_DIR"), paths.get("data_dir"), "data"))
    explicit_history_dir = _first(_env("HISTORY_DIR"), paths.get("history_dir"))
    history_dir_explicit = explicit_history_dir is not None
    history_dir = _resolve(explicit_history_dir if history_dir_explicit else data_dir / "history")
    model_dir = _resolve(_first(_env("MODEL_DIR"), paths.get("model_dir"), "clf"))

    start_date = str(_first(_env("START_DATE"), pipeline.get("start_date"), "") or "")
    if start_date:
        _parse_date(start_date, "start_date")

    settings = Settings(
        data_dir=data_dir,
        history_dir=history_dir,
        model_dir=model_dir,
        stock_list=str(
            _first(_env("STOCK_LIST"), pipeline.get("stock_list"), DEFAULT_STOCK_LIST)
        ),
        start_date=start_date,
        font_path=str(_first(_env("FONT_PATH"), charts.get("font_path"), DEFAULT_FONT_PATH)),
        log_level=validate_log_level(
            _first(_env("LOG_LEVEL"), logging_section.get("level"), "INFO")
        ),
        mail=_load_mail(mail_section),
        jquants=_load_jquants(jquants_section),
        _history_dir_explicit=history_dir_explicit,
    )
    logger.debug("Resolved settings from %s", path if path.is_file() else "defaults")
    return settings


def _load_jquants(section: dict[str, Any]) -> JQuantsSettings:
    """
    Resolve the J-Quants settings.

    The key comes from the environment alone. A key found under the
    jquants section of the configuration file is rejected rather than
    used, because accepting it would make writing a credential into a
    file in the working tree the documented way to configure this.
    """
    if "api_key" in section:
        raise ConfigurationError(
            "The J-Quants API key must not be written into the configuration file. "
            "Export {0} instead.".format(API_KEY_ENV)
        )

    return JQuantsSettings(
        api_key=(os.environ.get(API_KEY_ENV) or "").strip(),
        base_url=str(
            _first(_env("JQUANTS_BASE_URL"), section.get("base_url"), DEFAULT_BASE_URL)
        ).rstrip("/"),
        timeout=_as_positive_float(
            _first(_env("JQUANTS_TIMEOUT"), section.get("timeout"), DEFAULT_TIMEOUT),
            "jquants timeout",
        ),
        max_retries=_as_positive_int(
            _first(_env("JQUANTS_MAX_RETRIES"), section.get("max_retries"), DEFAULT_MAX_RETRIES),
            "jquants max_retries",
        ),
        request_interval=_as_non_negative(
            _first(
                _env("JQUANTS_REQUEST_INTERVAL"),
                section.get("request_interval"),
                DEFAULT_REQUEST_INTERVAL,
            ),
            "jquants request_interval",
        ),
        delay_days=_as_non_negative_int(
            _first(_env("JQUANTS_DELAY_DAYS"), section.get("delay_days"), DEFAULT_DELAY_DAYS),
            "jquants delay_days",
        ),
        retention_days=_as_retention_days(
            _first(
                _env("JQUANTS_RETENTION_DAYS"),
                section.get("retention_days"),
                DEFAULT_RETENTION_DAYS,
            ),
            "jquants retention_days",
        ),
    )


def _load_mail(section: dict[str, Any]) -> MailSettings:
    """ Resolve the notification settings and reject an invalid combination. """
    enabled = _as_bool(
        _first(_env("MAIL_ENABLED"), section.get("enabled"), False),
        "mail enabled",
    )
    sender = str(_first(_env("MAIL_FROM"), section.get("sender"), "") or "")
    recipient = str(_first(_env("MAIL_TO"), section.get("recipient"), "") or "")
    if enabled and not (sender and recipient):
        raise ConfigurationError(
            "mail is enabled but the sender or the recipient is not configured"
        )
    return MailSettings(
        enabled=enabled,
        host=str(_first(_env("MAIL_HOST"), section.get("host"), "localhost")),
        port=_as_port(_first(_env("MAIL_PORT"), section.get("port"), 25), "mail port"),
        sender=sender,
        recipient=recipient,
        hostname_suffix=str(
            _first(_env("MAIL_HOSTNAME_SUFFIX"), section.get("hostname_suffix"), "") or ""
        ),
    )

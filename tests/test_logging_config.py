import json
import logging

import pytest

from meetingpilot.logging_config import JsonLogFormatter, configure_logging


def test_json_formatter_includes_run_context_without_extra_record_fields():
    record = logging.LogRecord(
        "meetingpilot.orchestrator",
        logging.INFO,
        __file__,
        1,
        "run finished",
        (),
        None,
    )
    record.run_id = "run_example"
    record.step_id = "record"
    record.outcome = "BOOKED"

    payload = json.loads(JsonLogFormatter().format(record))

    assert payload["logger"] == "meetingpilot.orchestrator"
    assert payload["message"] == "run finished"
    assert payload["run_id"] == "run_example"
    assert payload["step_id"] == "record"
    assert payload["outcome"] == "BOOKED"
    assert "body" not in payload


def test_configure_logging_rejects_unknown_levels():
    with pytest.raises(ValueError, match="LOG_LEVEL"):
        configure_logging("VERBOSE")

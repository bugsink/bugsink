from sentry.at_597d25951d00.grouping.strategies.message import normalize_message_for_grouping

from .building_blocks.v1 import (
    get_exception_type_and_value_for_exception, get_exception_type_and_value_for_logmessage,
    get_title_for_exception_type_and_value,
)


def get_type_and_value_for_data(data):
    if data.get("exception"):
        return get_exception_type_and_value_for_exception(data, stringify_value=True)
    return get_exception_type_and_value_for_logmessage(data)


def default_issue_grouper(data, calculated_type, calculated_value):
    calculated_value = normalize_message_for_grouping(calculated_value)
    return get_title_for_exception_type_and_value(calculated_type, calculated_value)

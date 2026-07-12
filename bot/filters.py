from __future__ import annotations

import re

import regex
from loguru import logger

from database.models import KeywordRule

# 单条正则最长执行时间：防止灾难性回溯卡死事件循环(ReDoS)
REGEX_TIMEOUT_SECONDS = 0.5

# regex.Match 与 re.Match 是不同类型,统一用元组做 isinstance 判断
MatchTypes = (re.Match, regex.Match)


def match_keyword(text: str, rule: KeywordRule):
    """Check whether *text* matches the given keyword rule.

    For regex rules, returns the match object so callers can use
    capture groups for reply substitution ($1, $2, ...).
    For plain keyword rules, returns True/False.
    """
    if not text:
        return False
    try:
        if rule.is_regex:
            m = regex.search(
                rule.keyword, text,
                regex.IGNORECASE | regex.DOTALL,
                timeout=REGEX_TIMEOUT_SECONDS,
            )
            return m if m else False
        return rule.keyword.lower() in text.lower()
    except TimeoutError:
        logger.warning("Regex timeout in rule {} (possible ReDoS): {}", rule.id, rule.keyword)
        return False
    except regex.error:
        logger.warning("Invalid regex in rule {}: {}", rule.id, rule.keyword)
        return False


def substitute_reply(reply_text: str, match) -> str:
    """Replace $0, $1, $2, ... in reply_text with match groups.
    $0 = full match, $1 = first capture group, etc.
    """
    if not isinstance(match, MatchTypes):
        return reply_text
    result = reply_text.replace("$0", match.group(0))
    for i, g in enumerate(match.groups(), start=1):
        result = result.replace(f"${i}", g if g is not None else "")
    return result

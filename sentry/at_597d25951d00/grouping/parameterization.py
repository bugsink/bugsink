# copied from:
# https://github.com/getsentry/sentry/blob/597d25951d00a7d412f3aa047aa9d00fb6c66cd2/src/sentry/grouping/parameterization.py
#
# changed by Bugsink: only the regex-based Parameterizer is vendored. Sentry's tiktoken-backed
# UniqueIdExperiment and experiment plumbing are intentionally omitted to avoid that dependency.

import dataclasses
import re
from collections import defaultdict
from collections.abc import Sequence

__all__ = [
    # changed by Bugsink: omitted Sentry's experiment/callable exports:
    # "ParameterizationCallable",
    # "ParameterizationCallableExperiment",
    # "ParameterizationExperiment",
    # "ParameterizationRegexExperiment",
    # "UniqueIdExperiment",
    "ParameterizationRegex",
    "Parameterizer",
]


@dataclasses.dataclass
class ParameterizationRegex:

    name: str  # name of the pattern also used as group name in combined regex
    raw_pattern: str  # regex pattern w/o matching group name
    lookbehind: str | None = None  # positive lookbehind prefix if needed
    lookahead: str | None = None  # positive lookahead postfix if needed
    counter: int = 0
    # changed by Bugsink: on failure, skip positions where this rule is guaranteed to fail again.
    skip_on_failure: str | None = None
    # changed by Bugsink: cheap checks before trying the more expensive alternatives.
    requires: re.Pattern[str] | None = None

    # These need to be used with `(?x)` tells the regex compiler to ignore comments
    # and unescaped whitespace, so we can use newlines and indentation for better legibility.

    @property
    def pattern(self) -> str:
        """
        Returns the regex pattern for with as a named matching group and lookbehind/lookahead if needed.
        """
        prefix = rf"(?<={self.lookbehind})" if self.lookbehind else ""
        postfix = rf"(?={self.lookahead})" if self.lookahead else ""
        return rf"{prefix}(?P<{self.name}>{self.raw_pattern}){postfix}"

    @property
    def compiled_pattern(self) -> re.Pattern[str]:
        """
        Returns the compiled regex pattern for with as a named matching group and lookbehind/lookahead if needed.
        """
        if not hasattr(self, "_compiled_pattern"):
            pattern = self.pattern
            if self.skip_on_failure:
                pattern += "|" + self.skip_on_failure
            self._compiled_pattern = re.compile(rf"(?x){pattern}")
        return self._compiled_pattern

    def search(self, content: str, pos: int) -> re.Match[str] | None:
        # Only the actual rule has a named group. The other alternative consumes a failed run.
        match = self.compiled_pattern.search(content, pos)
        while match and match.lastgroup is None:
            match = self.compiled_pattern.search(content, match.end())
        return match


_EMAIL_LOCAL_CHAR = r"""[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]"""


DEFAULT_PARAMETERIZATION_REGEXES = [
    ParameterizationRegex(
        name="email",
        requires=re.compile(r"@"),
        # changed by Bugsink: SMTP limits the local part to 64 bytes (RFC 5321).
        skip_on_failure=_EMAIL_LOCAL_CHAR + "+",
        raw_pattern=_EMAIL_LOCAL_CHAR + r"""{1,64}@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*""",
    ),
    ParameterizationRegex(name="url", raw_pattern=r"""\b(wss?|https?|ftp)://[^\s/$.?#].[^\s]*"""),
    ParameterizationRegex(
        name="hostname",
        requires=re.compile(r"\."),
        # changed by Bugsink: starting later in these labels won't give us a different TLD.
        skip_on_failure=r"\b(?:[a-zA-Z0-9\-]{1,63}\.)+",
        raw_pattern=r"""
            # Top 100 TLDs. The complete list is 1000s long.
            \b
            ([a-zA-Z0-9\-]{1,63}\.)+?
            (
                (COM|NET|ORG|JP|DE|UK|FR|BR|IT|RU|ES|ME|GOV|PL|CA|AU|CN|CO|IN|NL|EDU|INFO|EU|CH|ID|AT|KR|CZ|MX|BE|TV|SE|TR|TW|AL|UA|IR|VN|CL|SK|LY|CC|TO|NO|FI|US|PT|DK|AR|HU|TK|GR|IL|NEWS|RO|MY|BIZ|IE|ZA|NZ|SG|EE|TH|IO|XYZ|PE|BG|HK|RS|LT|LINK|PH|CLUB|SI|SITE|MOBI|BY|CAT|WIKI|LA|GA|XXX|CF|HR|NG|JOBS|ONLINE|KZ|UG|GQ|AE|IS|LV|PRO|FM|TIPS|MS|SA|APP)|
                (com|net|org|jp|de|uk|fr|br|it|ru|es|me|gov|pl|ca|au|cn|co|in|nl|edu|info|eu|ch|id|at|kr|cz|mx|be|tv|se|tr|tw|al|ua|ir|vn|cl|sk|ly|cc|to|no|fi|us|pt|dk|ar|hu|tk|gr|il|news|ro|my|biz|ie|za|nz|sg|ee|th|io|xyz|pe|bg|hk|rs|lt|link|ph|club|si|site|mobi|by|cat|wiki|la|ga|xxx|cf|hr|ng|jobs|online|kz|ug|gq|ae|is|lv|pro|fm|tips|ms|sa|app)
            )
            \b
        """,
    ),
    ParameterizationRegex(
        name="ip",
        requires=re.compile(r":[0-9a-fA-F:]|\.[0-9]"),
        raw_pattern=r"""
            (
                ([0-9a-fA-F]{1,4}:){7,7}[0-9a-fA-F]{1,4}|
                ([0-9a-fA-F]{1,4}:){1,7}:|
                ([0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|
                ([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|
                ([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|
                ([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|
                ([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|
                [0-9a-fA-F]{1,4}:((:[0-9a-fA-F]{1,4}){1,6})|
                :((:[0-9a-fA-F]{1,4}){1,7}|:)|
                fe80:(:[0-9a-fA-F]{0,4}){0,4}%[0-9a-zA-Z]{1,}|
                ::(ffff(:0{1,4}){0,1}:){0,1}
                ((25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3,3}
                (25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])|
                ([0-9a-fA-F]{1,4}:){1,4}:
                ((25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3,3}
                (25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\b
            ) |
            (
                \b((25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3,3}
                (25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\b
            )
        """,
    ),
    ParameterizationRegex(
        name="uuid",
        raw_pattern=r"""\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b""",
    ),
    ParameterizationRegex(name="sha1", raw_pattern=r"""\b[0-9a-fA-F]{40}\b"""),
    ParameterizationRegex(name="md5", raw_pattern=r"""\b[0-9a-fA-F]{32}\b"""),
    ParameterizationRegex(
        name="date",
        requires=re.compile(r"\d"),
        raw_pattern=r"""
            # No word boundaries required around dates. Should there be?
            # RFC822, RFC1123, RFC1123Z
            ((?:Sun|Mon|Tue|Wed|Thu|Fri|Sat),\s\d{1,2}\s(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s\d{2,4}\s\d{1,2}:\d{1,2}(:\d{1,2})?\s([-\+][\d]{2}[0-5][\d]|(?:UT|GMT|(?:E|C|M|P)(?:ST|DT)|[A-IK-Z])))
            |
            # Similar to RFC822, but "Mon Jan 02, 1999", "Jan 02, 1999"
            (((?:Sun|Mon|Tue|Wed|Thu|Fri|Sat)\s)?(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s[0-3]\d,\s\d{2,4})
            |
            # RFC850
            ((?:Sunday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday),\s\d{2}-(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{2}\s\d{2}:\d{2}:\d{2}\s(?:UT|GMT|(?:E|C|M|P)(?:ST|DT)|[A-IK-Z]))
            |
            # RFC3339, RFC3339Nano
            (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z?([+-]?\d{2}:\d{2})?)
            |
            # Datetime:
            (\d{4}-?[01]\d-?[0-3]\d\s[0-2]\d:[0-5]\d:[0-5]\d)(\.\d+)?
            |
            # Kitchen
            (\d{1,2}:\d{2}(:\d{2})?(?: [aApP][Mm])?)
            |
            # Date
            (\d{4}-[01]\d-[0-3]\d)
            |
            # Time
            ([0-2]\d:[0-5]\d:[0-5]\d)
            |
            # Old Date Formats, TODO: possibly safe to remove?
            (
                (\d{4}-[01]\d-[0-3]\dT[0-2]\d:[0-5]\d:[0-5]\d\.\d+([+-][0-2]\d:[0-5]\d|Z))|
                (\d{4}-[01]\d-[0-3]\dT[0-2]\d:[0-5]\d:[0-5]\d([+-][0-2]\d:[0-5]\d|Z))|
                (\d{4}-[01]\d-[0-3]\dT[0-2]\d:[0-5]\d([+-][0-2]\d:[0-5]\d|Z))
            ) |
            (
                \b(?:(Sun|Mon|Tue|Wed|Thu|Fri|Sat)\s+)?
                (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+
                ([\d]{1,2})\s+
                ([\d]{2}:[\d]{2}:[\d]{2})\s+
                [\d]{4}
            ) |
            (
                \b(?:(Sun|Mon|Tue|Wed|Thu|Fri|Sat),\s+)?
                (0[1-9]|[1-2]?[\d]|3[01])\s+
                (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+
                (19[\d]{2}|[2-9][\d]{3})\s+
                (2[0-3]|[0-1][\d]):([0-5][\d])
                (?::(60|[0-5][\d]))?\s+
                ([-\+][\d]{2}[0-5][\d]|(?:UT|GMT|(?:E|C|M|P)(?:ST|DT)|[A-IK-Z]))
            )
        """,
    ),
    # changed by Bugsink: if there's no closing parenthesis on this line we can skip the
    # remaining datetime calls, but still need to recognize the other date formats above.
    ParameterizationRegex(
        name="date",
        raw_pattern=r"datetime.datetime\(.*?\)",
        skip_on_failure=r"datetime.datetime\(.*",
    ),
    ParameterizationRegex(name="duration", raw_pattern=r"""\b(\d+ms) | (\d(\.\d+)?s)\b"""),
    ParameterizationRegex(name="hex", raw_pattern=r"""\b0[xX][0-9a-fA-F]+\b"""),
    ParameterizationRegex(name="float", raw_pattern=r"""-\d+\.\d+\b | \b\d+\.\d+\b"""),
    ParameterizationRegex(name="int", raw_pattern=r"""-\d+\b | \b\d+\b"""),
    ParameterizationRegex(
        name="quoted_str",
        raw_pattern=r"""# Using `=`lookbehind which guarantees we'll only match the value half of key-value pairs,
            # rather than all quoted strings
            '([^']+)' | "([^"]+)"
        """,
        lookbehind="=",
    ),
    ParameterizationRegex(
        name="bool",
        raw_pattern=r"""# Using `=`lookbehind which guarantees we'll only match the value half of key-value pairs,
            # rather than all instances of the words 'true' and 'false'.
            True |
            true |
            False |
            false
        """,
        lookbehind="=",
    ),
]


DEFAULT_PARAMETERIZATION_REGEXES_MAP: dict[str, list[ParameterizationRegex]] = {}
for rule in DEFAULT_PARAMETERIZATION_REGEXES:
    DEFAULT_PARAMETERIZATION_REGEXES_MAP.setdefault(rule.name, []).append(rule)


# changed by Bugsink: omitted Sentry's ParameterizationCallable,
# ParameterizationCallableExperiment, ParameterizationRegexExperiment, and UniqueIdExperiment classes.
# UniqueIdExperiment depends on tiktoken and Sentry's experiment rollout plumbing.


class Parameterizer:
    def __init__(self, regex_pattern_keys: Sequence[str]):
        self.rules = [rule for key in regex_pattern_keys for rule in DEFAULT_PARAMETERIZATION_REGEXES_MAP[key]]
        self.matches_counter: defaultdict[str, int] = defaultdict(int)

    # changed by Bugsink: let each rule search ahead independently. A failed email match can
    # skip a whole word without preventing the hostname rule from looking inside that word.
    def parametrize_w_regex(self, content: str) -> str:
        rules = [rule for rule in self.rules if not rule.requires or rule.requires.search(content)]
        matches = {}
        parts = []
        pos = 0
        while pos < len(content):
            first = None
            for index, rule in enumerate(rules):
                # Keep later matches until a replacement overlaps them. A failed search stays failed.
                match = matches.get(index)
                if index not in matches or (match and match.start() < pos):
                    match = rule.search(content, pos)
                    matches[index] = match
                if match and (first is None or match.start() < first.start()):
                    first = match
                    if match.start() == pos:
                        break
            if first is None:
                break

            parts.append(content[pos:first.start()])
            parts.append(f"<{first.lastgroup}>")
            self.matches_counter[first.lastgroup] += 1
            pos = first.end()

        parts.append(content[pos:])
        return "".join(parts)

    # changed by Bugsink: omitted Sentry's experiment-running methods
    # (parametrize_w_experiments and get_successful_experiments).

    def parameterize_all(self, content: str) -> str:
        return self.parametrize_w_regex(content)

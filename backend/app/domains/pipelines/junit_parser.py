from decimal import Decimal, InvalidOperation
import json
from xml.etree import ElementTree as ET


def parse_junit(content: bytes) -> dict:
    """Import aggregate counts only. Discard case names, traces and console output."""
    if len(content) > 32 * 1024 * 1024:
        raise ValueError("Report too large")
    try:
        if content.lstrip().startswith(b"{"):
            report = json.loads(content, parse_float=Decimal)
            failed = report["failCount"]
            skipped = report["skipCount"]
            total = report.get("totalCount")
            passed = report["passCount"] if total is None else total - failed - skipped
            counts = [passed, failed, skipped, 0]
            duration = report.get("duration")
        else:
            # Decode first so UTF-16 declarations cannot evade the DTD restriction.
            xml = content.decode("utf-8-sig")
            if "<!DOCTYPE" in xml.upper():
                raise ValueError("Unsupported report")
            root = ET.fromstring(xml)
            if root.tag not in {"testsuite", "testsuites"}:
                raise ValueError("Invalid suite")
            suites = [s for s in root.iter("testsuite") if s.find("testsuite") is None]
            if not suites and "tests" not in root.attrib:
                raise ValueError("Missing suite")
            counts = [0, 0, 0, 0]
            for suite in suites or [root]:
                cases = suite.findall("testcase")
                failed, skipped, errors = (
                    int(suite.get(attr, str(sum(c.find(tag) is not None for c in cases))))
                    for attr, tag in (("failures", "failure"), ("skipped", "skipped"), ("errors", "error"))
                )
                passed = int(suite.get("tests", str(len(cases)))) - failed - skipped - errors
                part = [passed, failed, skipped, errors]
                if min(part) < 0:
                    raise ValueError("Invalid suite counts")
                counts = [a + b for a, b in zip(counts, part, strict=True)]
            duration = root.get("time")
            if duration is None and suites and all("time" in s.attrib for s in suites):
                duration = sum(Decimal(s.attrib["time"]) for s in suites)
        if any(type(n) is not int or n < 0 for n in counts):
            raise ValueError("Invalid report counts")
        ms = None
        if duration is not None:
            value = Decimal(str(duration))
            if not value.is_finite() or not 0 <= value <= 10**12:
                raise ValueError("Invalid duration")
            ms = format((value * 1000).quantize(Decimal("0.000001")), "f")
        return dict(
            zip(("passed", "failed", "skipped", "errors"), counts, strict=True),
            duration_ms=ms,
        )
    except (KeyError, TypeError, ET.ParseError, InvalidOperation) as exc:
        raise ValueError("Invalid JUnit report") from exc

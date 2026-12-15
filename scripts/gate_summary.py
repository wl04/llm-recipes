"""Summarize the lane's local pytest JUnit report for the log and the Actions job page."""

import sys
from html import escape
from xml.etree import ElementTree


def summarize(lane: str, report: str) -> None:
    suite = ElementTree.parse(report).find("testsuite")
    if suite is None or not (cases := suite.findall("testcase")):
        raise SystemExit("Missing pytest cases")
    print(f"### {lane}: {len(cases)} cases in {suite.attrib['time']}s (pytest)")
    print("\nSlowest cases including setup and teardown:\n<pre>")
    for case in sorted(cases, key=lambda item: float(item.attrib["time"]), reverse=True)[:5]:
        name = f"{case.attrib['classname']}::{case.attrib['name']}"
        print(f"{case.attrib['time']}s  {escape(name)}")
    print("</pre>")
    if int(suite.attrib["skipped"]):
        raise SystemExit("The CPU gate does not allow skipped tests")


if __name__ == "__main__":
    summarize(sys.argv[1], sys.argv[2])

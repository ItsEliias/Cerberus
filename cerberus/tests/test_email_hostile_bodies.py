"""Opening a mail must not hang the server, whatever the sender wrote."""
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest

import mcp_servers.email_server as mcp_email
import routes.email_helpers as eh
from src.email_thread_parser import parse_thread


def timed(fn):
    started = time.process_time()
    result = fn()
    # Generous for a slow machine: the unbounded versions take minutes.
    assert time.process_time() - started < 5
    return result


@pytest.mark.parametrize("unit", ["\n>", "From: ", "De: ", " ", "\t", "\n", "On a wrote: ", "On a wrote:\n",
                                  "2026-01-01 12:34 a b c ", "From: a\n"])
def test_plain_text_threads_are_parsed_in_bounded_time(unit):
    timed(lambda: parse_thread(None, unit * (40000 // len(unit)) + "x"))


@pytest.mark.parametrize("html", [
    "<blockquote>" * 3300,
    "<blockquote></blockquote>" * 3000 + "<br>x" * 5000,
    "On a, " * 6000 + "<br>On a wrote:<blockquote>q</blockquote>",
])
def test_html_threads_are_parsed_in_bounded_time(html):
    timed(lambda: parse_thread(html, None))


@pytest.mark.parametrize("extract", [eh._extract_text, mcp_email._extract_text])
def test_tag_stripping_is_linear(extract):
    msg = MIMEMultipart()
    msg.attach(MIMEText("<p>Hello <b>you</b></p>" + "<" * 400_000, "html", "utf-8"))
    assert timed(lambda: extract(msg)).startswith("Hello you<<")


def test_ordinary_threads_are_still_split():
    turns = parse_thread(None, "Thanks!\n\nOn Mon, May 4, 2026 at 3:06 PM, Bob <bob@x.org> wrote:\n> Hi  \n"
                               ">\n> From: Al <a@b.co>\n> Sent: Monday\n> Subject: x\n>\n> older")
    assert [t["level"] for t in turns] == [0, 1, 2]
    assert "Bob <bob@x.org>" in turns[1]["meta"]
    turns = parse_thread("<p>New</p><blockquote>Old<blockquote>Older</blockquote></blockquote><p>Tail</p>", None)
    assert [(t["level"], t["body_html"]) for t in turns] == [
        (0, "<p>Tail</p><br><br><p>New</p>"), (1, "Old"), (2, "Older")]

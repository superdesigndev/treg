"""The billing statement: one team's charges and credits between two UTC days, as a PDF.

Read only from the ledger, over the same non-zero `settle` entries the daily spend rollup sums, so a
statement and the Usage page agree. The text is real and every amount is exact, because the
reader may be an agent that has nothing but this file.
"""

from __future__ import annotations

import asyncio
import io
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import func, literal_column, select

from ..infra.db import get_report_session
from ..models import CreditBlock, LedgerEntry, Org
from ..timeutil import utcnow_naive

MAX_DAYS = 366       # the date range picker's own limit
MAX_ROWS = 20_000    # rows listed per table; the totals always cover the whole period

_GRANT_LABELS = {
    "topup_bonus": "Top-up bonus", "affiliate_bonus": "Top-up bonus", "bonus_heal": "Top-up bonus",
    "signup": "Signup credit", "campaign": "Promotional credit",
}


@dataclass(frozen=True)
class Line:
    at: datetime
    what: str
    ref: str
    amount_micro: int


@dataclass(frozen=True)
class Section:
    lines: list[Line]     # newest first, at most MAX_ROWS
    count: int            # every row of the period, listed or not
    total_micro: int      # over `count`


@dataclass(frozen=True)
class Statement:
    team: str
    slug: str
    first: date
    last: date
    generated_at: datetime
    charges: Section
    credits: Section


def exact_usd(micro: int) -> str:
    whole, part = divmod(abs(micro), 1_000_000)
    return f"{'-' if micro < 0 else ''}${whole:,}.{part:06d}"


def _credit_label(kind: str, meta: dict) -> str:
    if kind == "topup":
        return "Auto top-up" if meta.get("auto") else "Manual top-up"
    if kind == "revoke":
        return "Credit removed after a refund"
    if meta.get("customer_note"):
        return f"Credit from treg: {meta['customer_note']}"
    if meta.get("block_kind") == "earned":
        return "Tool earnings"
    return _GRANT_LABELS.get(str(meta.get("source") or ""), "Credit from treg")


async def _section(db, where: list, line) -> Section:
    rows = (await db.execute(
        select(LedgerEntry.created_at, LedgerEntry.kind, LedgerEntry.endpoint_id, LedgerEntry.call_id,
               LedgerEntry.amount_micro, LedgerEntry.meta if line is _credit else literal_column("NULL"))
        .where(*where).order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc()).limit(MAX_ROWS + 1)
    )).all()
    lines = [line(*row) for row in rows[:MAX_ROWS]]
    if len(rows) <= MAX_ROWS:
        return Section(lines, len(lines), sum(item.amount_micro for item in lines))
    count, total = (await db.execute(
        select(func.count(), func.sum(LedgerEntry.amount_micro)).where(*where))).one()
    total = int(total)
    return Section(lines, int(count), -total if line is _charge else total)


def _charge(at, kind, endpoint_id, call_id, amount, meta) -> Line:
    return Line(at, endpoint_id or "unknown", call_id or "", -int(amount))


def _credit(at, kind, endpoint_id, call_id, amount, meta) -> Line:
    return Line(at, _credit_label(kind, meta or {}), "", int(amount))


async def load(org: Org, first: date, last: date) -> Statement:
    """The statement's rows. Holds a report slot and a connection only while it reads."""
    org_id, team, slug = org.id, org.name, org.slug
    window = [LedgerEntry.org_id == org_id, LedgerEntry.amount_micro != 0,
              LedgerEntry.created_at >= datetime.combine(first, time()),
              LedgerEntry.created_at < datetime.combine(last + timedelta(days=1), time())]
    # Postgres matches the partial settle, topup and grant indexes only on a constant kind.
    def kind(name: str):
        return LedgerEntry.kind == literal_column(f"'{name}'")

    async with asynccontextmanager(get_report_session)() as db:
        charges = await _section(db, [*window, kind("settle")], _charge)
        funding = [await _section(db, [*window, kind("topup")], _credit),
                   await _section(db, [*window, kind("grant")], _credit),
                   await _section(db, [*window, kind("revoke"), LedgerEntry.block_id.in_(
                       select(CreditBlock.id).where(CreditBlock.org_id == org_id))], _credit)]
    lines = sorted((item for part in funding for item in part.lines), key=lambda item: item.at, reverse=True)
    credits = Section(lines[:MAX_ROWS], sum(p.count for p in funding), sum(p.total_micro for p in funding))
    return Statement(team, slug, first, last, utcnow_naive(), charges, credits)


_WIDTH, _HEIGHT = A4
_LEFT, _RIGHT, _TOP, _BOTTOM = 40, _WIDTH - 40, _HEIGHT - 44, 48
_WHAT_X, _REF_X, _AMOUNT_WIDTH = _LEFT + 92, _LEFT + 268, 62
_SIZE, _LEADING = 7.5, 10
_INK, _MUTED, _RULE = 0.1, 0.42, 0.85


def _font_for(text: str, bold: bool = False) -> tuple[str, str]:
    """A font that can draw `text`, and the text with what it cannot draw replaced by `?`. The
    CID fonts are the PDF reader's own, so nothing is embedded or shipped."""
    for font, codec in (("Helvetica-Bold" if bold else "Helvetica", "cp1252"),
                        ("STSong-Light", "gbk"), ("HYSMyeongJo-Medium", "euc_kr")):
        try:
            text.encode(codec)
        except UnicodeEncodeError:
            continue
        if codec != "cp1252" and font not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(UnicodeCIDFont(font))
        return font, text
    return "Helvetica", text.encode("cp1252", "replace").decode("cp1252")


def _wrap(text: str, font: str, size: float, width: float) -> list[str]:
    """Break at a space, or anywhere in a word that is itself too long: a cut id would be useless to
    whoever checks it."""
    if pdfmetrics.stringWidth(text, font, size) <= width:
        return [text]
    out, line = [], ""
    for char in text:
        if line and pdfmetrics.stringWidth(line + char, font, size) > width:
            head, space, tail = line.rpartition(" ")
            out.append(head if space else line)
            line = tail if space else ""
        line += char
    return [*out, line]


class _Pages:
    def __init__(self, statement: Statement) -> None:
        self.buffer = io.BytesIO()
        self.canvas = Canvas(self.buffer, pagesize=A4)
        self.canvas.setTitle(f"treg billing statement {statement.first} to {statement.last}")
        self.canvas.setAuthor("treg")
        self.footer = f"treg billing statement - {statement.slug} - {statement.first} to {statement.last} (UTC)"
        self.page = 1
        self.y = _TOP

    def text(self, x: float, text: str, *, size: float = 9, gray: float = _INK, bold: bool = False,
             width: float = _RIGHT - _LEFT) -> None:
        font, text = _font_for(" ".join(text.split()), bold)
        for part in _wrap(text, font, size, width):
            self.room(size + 4)
            self.canvas.setFillGray(gray)
            self.canvas.setFont(font, size)
            self.canvas.drawString(x, self.y, part)
            self.y -= size + 4

    def room(self, height: float) -> bool:
        """Start a page when `height` does not fit; true when it did."""
        if self.y - height >= _BOTTOM:
            return False
        self.end_page()
        self.canvas.showPage()
        self.page += 1
        self.y = _TOP
        return True

    def end_page(self) -> None:
        self.canvas.setFillGray(_MUTED)
        self.canvas.setFont("Helvetica", 7)
        self.canvas.drawString(_LEFT, 28, self.footer)
        self.canvas.drawRightString(_RIGHT, 28, f"Page {self.page}")

    def rule(self) -> None:
        self.canvas.setStrokeGray(_RULE)
        self.canvas.line(_LEFT, self.y + _LEADING - 2, _RIGHT, self.y + _LEADING - 2)

    def cells(self, at: str, what: list[str], what_font: str, ref: list[str], amount: str, *,
              gray: float = _INK, bold: bool = False) -> None:
        plain = "Helvetica-Bold" if bold else "Helvetica"
        canvas = self.canvas
        canvas.setFillGray(gray)
        canvas.setFont(plain, _SIZE)
        canvas.drawString(_LEFT, self.y, at)
        canvas.setFont(what_font, _SIZE)
        canvas.drawString(_WHAT_X, self.y, what[0])
        if ref[0]:
            canvas.setFont(plain, _SIZE)
            canvas.drawString(_REF_X, self.y, ref[0])
        canvas.setFont(plain, _SIZE)
        canvas.drawRightString(_RIGHT, self.y, amount)
        self.y -= _LEADING
        for i in range(1, max(len(what), len(ref))):
            if i < len(what):
                canvas.setFont(what_font, _SIZE)
                canvas.drawString(_WHAT_X, self.y, what[i])
            if i < len(ref):
                canvas.setFont(plain, _SIZE)
                canvas.drawString(_REF_X, self.y, ref[i])
            self.y -= _LEADING

    def table(self, section: Section, what: str, ref: str) -> None:
        def head() -> None:
            self.cells("Time (UTC)", [what], "Helvetica-Bold", [ref], "Amount (USD)", bold=True)
            self.rule()
            self.y -= 2

        self.room(4 * _LEADING)
        head()
        what_width = (_REF_X if ref else _RIGHT - _AMOUNT_WIDTH) - _WHAT_X - 8
        ref_width = _RIGHT - _AMOUNT_WIDTH - _REF_X - 8
        for item in section.lines:
            font, text = _font_for(" ".join(item.what.split()))
            what_lines = _wrap(text, font, _SIZE, what_width)
            ref_lines = _wrap(item.ref, "Helvetica", _SIZE, ref_width)
            if self.room(_LEADING * max(len(what_lines), len(ref_lines))):
                head()
            self.cells(f"{item.at:%Y-%m-%d %H:%M:%S}", what_lines, font, ref_lines, exact_usd(item.amount_micro))


def render(statement: Statement) -> bytes:
    pages = _Pages(statement)
    pages.text(_LEFT, "treg billing statement", size=17, bold=True)
    pages.y -= 6
    pages.text(_LEFT, f"Team: {statement.team} ({statement.slug})", size=10)
    pages.text(_LEFT, f"Period: {statement.first} to {statement.last}, both days included (UTC)", size=10)
    pages.text(_LEFT, f"Generated: {statement.generated_at:%Y-%m-%d %H:%M:%S} UTC", size=10)
    pages.y -= 8

    charges, credits = statement.charges, statement.credits
    pages.text(_LEFT, f"Total charged: {exact_usd(charges.total_micro)} USD in {charges.count:,} "
               f"{'charge' if charges.count == 1 else 'charges'}", size=11, bold=True)
    pages.text(_LEFT, f"Net top-ups and credits: {exact_usd(credits.total_micro)} USD in {credits.count:,} "
               f"{'entry' if credits.count == 1 else 'entries'}", size=11, bold=True)
    pages.y -= 4
    for note in (
        "All times are UTC. A charge's time is when it was settled, which can be shortly after the call was made.",
        "Amounts are exact US dollars, not rounded to cents.",
        "Not listed: free calls, calls on the team's own keys (treg does not charge for them), and charges not yet "
        "settled when this file was made. SSO subscription invoices are billed separately.",
    ):
        pages.text(_LEFT, note, size=8, gray=_MUTED)

    for title, section, what, ref, empty in (
        ("Charges", charges, "Tool", "Call ID", "No charges in this period."),
        ("Top-ups and credits", credits, "Description", "", "No top-ups or credits in this period."),
    ):
        pages.y -= 14
        pages.room(6 * _LEADING)
        pages.text(_LEFT, title, size=12, bold=True)
        if section.count > len(section.lines):
            listed = sum(item.amount_micro for item in section.lines)
            pages.text(_LEFT, f"This list is incomplete: it holds the newest {len(section.lines):,} of "
                       f"{section.count:,} rows, adding up to {exact_usd(listed)}. The total covers all of "
                       "them. Export a shorter period to see every row.", size=8.5, bold=True)
        pages.y -= 4
        if not section.lines:
            pages.text(_LEFT, empty, gray=_MUTED)
            continue
        pages.table(section, what, ref)
        pages.room(2 * _LEADING)
        pages.rule()
        pages.y -= 2
        pages.cells("Total", [""], "Helvetica", [""], exact_usd(section.total_micro), bold=True)
    pages.end_page()
    pages.canvas.save()
    return pages.buffer.getvalue()


async def statement_pdf(org: Org, first: date, last: date) -> bytes:
    statement = await load(org, first, last)
    return await asyncio.to_thread(render, statement)

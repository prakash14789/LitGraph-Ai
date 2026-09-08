"""PDF -> structured paper data. PyMuPDF (fitz) does the heavy lifting —
text extraction already normalizes single-column/two-column/LaTeX layouts
into reading order, so section detection is just a header-line heuristic
(matches known academic section names) rather than font/layout analysis.
"""

import re
from collections import Counter
from dataclasses import dataclass

import fitz  # PyMuPDF

_SECTION_HEADERS = [
    "abstract",
    "introduction",
    "related work",
    "background",
    "method",
    "methods",
    "methodology",
    "approach",
    "model architecture",
    "architecture",
    "proposed method",
    "system description",
    "training",
    "experiments",
    "experimental setup",
    "evaluation",
    "results",
    "discussion",
    "conclusion",
    "conclusions",
    "future work",
    "limitations",
    "acknowledgments",
    "acknowledgements",
    "references",
    "appendix",
]
# A standalone line that IS a header: optional numbering ("3.2", "IV."),
# then one of the known header phrases, nothing else on the line.
_HEADER_RE = re.compile(
    r"^\s*(?:[\divxIVX]+[.\)]\s*)*(" + "|".join(_SECTION_HEADERS) + r")\s*$",
    re.IGNORECASE,
)
_NUMBERED_REF_RE = re.compile(r"\n(?=\[?\d{1,3}\]?[.\s])")
# Fallback for name-year style refs (no leading number): split before a line
# that looks like it starts a new "Author(s). YEAR." citation. Imperfect —
# long multi-author bylines can still split mid-list — but far better than
# leaving the whole references section as one blob. Ceiling: proper
# reference parsing is what GROBID exists for (see architecture doc §—
# considered, not implemented, too heavy for this project).
_NAME_YEAR_REF_RE = re.compile(
    r"\n(?=[A-Z][\w\-À-ÿ]*[.,]?\s[^\n]{0,120}?(?:19|20)\d{2}\.)", re.DOTALL
)
# Byline noise: a line that isn't itself an author name — footnote/symbol-
# only markers, an email address (bare or the "{a,b,c}@domain" shared-
# institutional style), or an affiliation/institution line. Live finding:
# these sit right after the real author names on several real papers
# (Attention Is All You Need, T5, XLNet, DistilBERT) and were getting
# swept into the author list by the multi-line collector below.
_NOISE_LINE_RE = re.compile(
    r"^[†‡∗\*\d\s,]*$"
    r"|^\{.*\}.*@.*\..*$"
    # A curly-brace shared-email block ("{yinhanliu,myleott,...}@fb.com")
    # can itself wrap across two lines — the alternative above only matches
    # when the closing "}" and "@" are on the same line. A real author name
    # never starts with a literal "{", so any line opening with one is
    # noise regardless of whether it's self-contained on this line.
    r"|^\{"
    r"|.*@[\w.-]+\.\w+.*$"
    r"|^\s*(university|college|department|institute|lab|google|microsoft|stanford|mit)\b"
    # A line that STARTS with a footnote marker followed by real text is an
    # affiliation footnote ("† Paul G. Allen School of...", "§ Facebook
    # AI") regardless of which institution it names — RoBERTa's real PDF
    # live finding: the keyword list above only knows a handful of
    # institutions by name and missed these. An author's own trailing
    # marker ("Yinhan Liu∗§") is a suffix, not a line-leading prefix, so
    # this can't mistake a real name line for noise.
    r"|^[†‡∗\*§]+\s+\S",
    re.IGNORECASE,
)
# Bumped from the original 4 (EVAL-002 live finding, ELECTRA's real PDF):
# that cap counted genuine author-name lines, but a per-author-block byline
# (name/affiliation/email repeated per author, see _extract_metadata) needs
# one slot per author, not per whole-byline chunk — 4 was silently truncating
# any paper with more than 4 authors laid out that way.
_MAX_AUTHOR_LINES = 12
# Safety cap on total lines scanned hunting for authors before "abstract" —
# guards against a runaway scan if a PDF never has "abstract" on its own
# line (noise lines are skipped, not a stop condition, so without this the
# loop would otherwise only be bounded by the page's line count).
_MAX_PREAMBLE_SCAN_LINES = 40
# Footnote/affiliation markers stuck directly against a name with no space
# (e.g. "Yinhan Liu∗§", RoBERTa's real PDF) — trailing only, so a genuine
# name character is never eaten. Extended to trailing digits (DeBERTa's real
# PDF: "Pengcheng He1", a numbered-affiliation superscript OCR'd as a plain
# digit) — same marker convention as the symbol case, just numeric.
_FOOTNOTE_MARKER_RE = re.compile(r"[\s†‡∗\*§\d]+$")
# EVAL-002 live finding (ALBERT's real PDF): a numbered-affiliation key line
# ("1Google Research  2Toyota Technological Institute at Chicago") survives
# _NOISE_LINE_RE (that regex only matches an institution keyword at the very
# START of the line, but here a digit sits there instead) and then survives
# the comma-split below too, since a two-affiliation line has no comma
# between them — it becomes one bogus "author". Checked per split TOKEN,
# not just per whole line, so it also catches a numbered affiliation that
# rides along on the same line as real names ("Name A1, Name B2, 1Google
# Research"). A real author name never starts with a digit glued straight
# to a letter — that leading "^\d+[A-Za-z]" shape alone is a generic,
# paper-independent signal, not a specific institution name.
_AFFILIATION_TOKEN_RE = re.compile(
    r"^\d+[A-Za-z]"
    r"|\b(university|college|school|department|institute|laboratory|corporation|technologies|technological)\b",
    re.IGNORECASE,
)

# EXTRACT-QUALITY live finding: scanned/OCR'd journal reprints (Milgram
# 1963, Burger 2009) broke "title = largest font on page 1" in two distinct
# ways that have nothing to do with column order — (1) OCR occasionally
# emits a garbled 2-4-character fragment at a wildly wrong (huge) estimated
# font size, and (2) plain print typography can legitimately put a bigger
# font than the title on the page (a drop-cap first letter of the body
# text, in Burger's case 48pt vs the title's 22pt). Both got selected as
# "the title" with nothing downstream to say "that's not a title" before it
# was written to Postgres and fed the AUTHORED_BY author-list scan starting
# right after it. This isn't two-column-order scrambling (Attention/
# DeBERTa are multi-column-adjacent too and extract fine) — it's the
# heuristic having zero floor on what counts as title-shaped text.
_TITLE_BOILERPLATE_RE = re.compile(
    r"\b(reprinted|copyright|all rights reserved|permission is granted|"
    r"published (?:as|in)|proceedings of|issn\b|doi:)",
    re.IGNORECASE,
)
# ponytail: two floors, not a real title-classifier. A pure letter-count
# floor alone can't work — ALBERT's real PDF anchor line ("ALBERT: A LITE
# BERT", 15 letters) and Milgram's real masthead fragment that must be
# rejected ("College Division.", ALSO 15 letters) are the same length, so
# no single character threshold separates them. Word count does: a real
# title is essentially always >=3 words UNLESS it's short enough to also
# clear a higher letter-count floor ("Replicating Milgram", 2 words, 18
# letters — Burger's real PDF). Ceiling: a genuine 1-2-word title under 18
# letters would still be missed and fall through to the next candidate;
# revisit with a real layout/title classifier if that turns out to matter.
_MIN_TITLE_WORDS = 3
_MIN_TITLE_ALPHA_CHARS_SHORT = 18
# Ceiling on the MERGED multi-line title (not just one candidate line) —
# same 300-char budget _looks_like_title enforces on a single line, applied
# to the running total so a runaway merge (see below) can't blow past it a
# little at a time. A real title basically never needs this many lines.
_MAX_TITLE_ALPHA_CHARS = 300
# A real title essentially never wraps to more than ~3 physical lines even
# when merging is generous — Asch's real PDF (near-zero font-size variation
# between title/byline/section-header, see below) merged straight through
# the byline, affiliation, and into a section header before either the size
# ratio or the char-length cap ever fired. Burger's and DeBERTa's real
# 2-line titles need exactly 1 continuation line each, well under this.
_MAX_TITLE_CONTINUATION_LINES = 3
# How far a continuation line's font size may drop from the anchor title
# line's and still count as "still the title, just smaller on this wrapped
# line" (multi-size 2-line titles, e.g. Burger's real PDF: "Replicating
# Milgram" at 22pt then "Would People Still Obey Today?" at 16pt, ratio
# ≈0.73). Must stay above every real title/byline ratio seen (Attention/
# DeBERTa's real PDFs: byline at ~0.58x the title) or the byline merges
# into the title and "authors" scanning starts one line too late and finds
# nothing — tests/unit/test_pdf_parser.py's synthetic fixtures use an
# 11pt/18pt ≈0.61 title/byline ratio, which pins the floor this needs to
# clear.
_TITLE_CONTINUATION_SIZE_RATIO = 0.65


def _looks_like_title(text: str) -> bool:
    """General floor for "is this plausibly a paper title", not a real NLP
    classifier — rejects the shapes that actually broke (OCR noise, drop
    caps, copyright/venue boilerplate), not an exhaustive title grammar."""
    text = text.strip()
    if not text or len(text) > 300:
        return False
    first_alpha = next((c for c in text if c.isalpha()), None)
    if first_alpha is None or not first_alpha.isupper():
        return False
    if _TITLE_BOILERPLATE_RE.search(text):
        return False
    alpha_chars = sum(c.isalpha() for c in text)
    # Mostly digits/punctuation (a volume/issue stamp: "Whole No. 416,
    # 1956", Asch's real PDF) can still rack up >=3 whitespace tokens
    # without being title-shaped at all — the word-count floor below only
    # means something once this content-quality gate has already passed.
    if alpha_chars / len(text) <= 0.5:
        return False
    if len(text.split()) >= _MIN_TITLE_WORDS:
        return True
    return alpha_chars >= _MIN_TITLE_ALPHA_CHARS_SHORT


# Author-name validation mirrors the title one: cheap shape checks aimed at
# the concrete garbage this pipeline actually produced (copyright-notice
# fragments, sentence clauses split on commas), not real name parsing.
_AUTHOR_BOILERPLATE_WORDS = {
    "copyright",
    "reserved",
    "reprinted",
    "journal",
    "rights",
    "vol",
    "no",
    "association",
    "inc",
    "issn",
    "doi",
    "publisher",
    "press",
}
# A real name's non-first words are occasionally short lowercase particles
# ("van", "der", "de", "la") — anything lowercase and LONGER than that is
# far more likely a stray word from a sentence fragment ("obedience they
# were") than part of a name.
_MAX_LOWERCASE_PARTICLE_LEN = 3


def _looks_like_author_name(text: str) -> bool:
    text = text.strip()
    if not text or len(text) > 60:
        return False
    if any(ch.isdigit() for ch in text):
        return False
    words = text.split()
    if not words or not words[0][0].isalpha() or not words[0][0].isupper():
        return False
    for word in words[1:]:
        core = word.strip(".,'-")
        if core.islower() and len(core) > _MAX_LOWERCASE_PARTICLE_LEN:
            return False
    low_words = {w.lower().strip(".,") for w in words}
    if low_words & _AUTHOR_BOILERPLATE_WORDS:
        return False
    return sum(c.isalpha() for c in text) >= 2


def _drop_repeated_entries(authors: list[str]) -> list[str]:
    """EXTRACT-QUALITY live finding (word2vec's real PDF, arXiv:1310.4546):
    a per-author interleaved byline block ("Tomas Mikolov / Google Inc. /
    Mountain View / mikolov@google.com", repeated once per author, same
    layout _NOISE_LINE_RE's per-author-block comment already documents for
    ELECTRA) can leak a bare city name past every check above — no digits,
    no institution keyword, no email, genuinely Title Case and name-shaped
    on its own. What gives it away is cross-entry, not visible looking at
    one string alone: it recurs once per author, identically, and real
    co-authors essentially never share the exact same full name string.
    Ceiling: two genuinely different people who happen to share a name
    (rare) would both get dropped here — an acceptable trade against
    silently writing "Mountain View" into the graph as a person 5 times."""
    counts = Counter(authors)
    return [a for a in authors if counts[a] == 1]


@dataclass
class ParsedTable:
    page_number: int  # 1-indexed
    markdown: str


@dataclass
class ParsedPaper:
    full_text: str
    pages: list[str]  # raw per-page text — INGEST-002 needs this for page_number metadata
    sections: dict[str, str]
    references: list[str]
    title: str | None
    authors: list[str] | None
    tables: list[ParsedTable]
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def parse_pdf(path: str) -> ParsedPaper:
    """Never raises — a parse failure comes back as ParsedPaper(error=...)."""
    try:
        doc = fitz.open(path)
    except Exception as exc:
        return _failed(f"could not open PDF: {exc}")

    try:
        # EVAL-001 live finding: PyMuPDF occasionally extracts a NUL byte
        # (0x00) from certain PDFs (malformed/embedded font content) —
        # ELECTRA's real arXiv PDF hit this. Postgres's UTF8 text columns
        # reject NUL outright, and that failure then cascaded into a 2nd
        # failure inside the pipeline's own error handling (see
        # pipeline.py), orphaning the job. Stripped once, at the source,
        # so every downstream consumer (DB, chunker, embeddings) never
        # sees it — cheaper than requiring every writer to remember to
        # sanitize.
        pages = [page.get_text().replace("\x00", "") for page in doc]
        full_text = "\n".join(pages)
        sections = _split_sections(full_text)
        references = _extract_references(sections.get("references", ""))
        title, authors = _extract_metadata(doc)
        title = title.replace("\x00", "") if title else title
        authors = [a.replace("\x00", "") for a in authors] if authors else authors
        tables = _extract_tables(doc)
    except Exception as exc:
        return _failed(f"could not parse PDF content: {exc}")
    finally:
        doc.close()

    return ParsedPaper(
        full_text=full_text,
        pages=pages,
        sections=sections,
        references=references,
        title=title,
        authors=authors,
        tables=tables,
    )


def _failed(message: str) -> ParsedPaper:
    return ParsedPaper(
        full_text="",
        pages=[],
        sections={},
        references=[],
        title=None,
        authors=None,
        tables=[],
        error=message,
    )


def _split_sections(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {"preamble": []}  # title/authors/abstract before first header
    current = "preamble"
    for line in text.splitlines():
        match = _HEADER_RE.match(line)
        if match:
            current = match.group(1).lower()
            sections.setdefault(current, [])
            continue
        sections[current].append(line)

    result = {name: "\n".join(body).strip() for name, body in sections.items()}
    result = {name: body for name, body in result.items() if body}

    # ponytail: naive header-line matching — misses headers PyMuPDF splits
    # across spans, non-English section names, or unconventional naming.
    # Fallback: whole paper as one section rather than pretend we found structure.
    if len(result) <= 1:
        return {"full_text": text}
    return result


def _extract_references(references_section: str) -> list[str]:
    if not references_section:
        return []
    # Try both styles, keep whichever actually segmented (more pieces == it
    # found real boundaries; a false-positive single match on the wrong
    # style still leaves one giant piece, which the other style beats).
    numbered = _clean_ref_entries(_NUMBERED_REF_RE.split(references_section))
    name_year = _clean_ref_entries(_NAME_YEAR_REF_RE.split(references_section))
    return numbered if len(numbered) >= len(name_year) else name_year


def _clean_ref_entries(entries: list[str]) -> list[str]:
    return [e.strip().replace("\n", " ") for e in entries if e.strip()]


def _extract_metadata(doc: fitz.Document) -> tuple[str | None, list[str] | None]:
    """Best-effort only (per ticket: 'authors if detectable') — title is the
    largest text span on page 1 that survives _looks_like_title (not just
    the single largest, see its docstring); authors is whatever non-blank,
    name-shaped line follows it before "abstract". No real name parsing,
    just validated candidate strings."""
    if doc.page_count == 0:
        return None, None
    first_page = doc[0]
    # Horizontal lines only — arXiv (and similar) PDFs stamp a rotated
    # "arXiv:xxxx.xxxxx [cs.XX] date" watermark down the page edge that's
    # often the single largest font on the page, out-sizing the real title.
    lines = [
        {"size": max((s["size"] for s in line["spans"]), default=0.0), "text": text}
        for block in first_page.get_text("dict")["blocks"]
        for line in block.get("lines", [])
        if line.get("dir", (1, 0))[1] == 0
        and (text := "".join(s["text"] for s in line["spans"]).strip())
    ]
    if not lines:
        return None, None

    # Walk candidates largest-font-first (stable sort keeps original reading
    # order among ties) and take the first one that actually looks like a
    # title — NOT just the single largest span. See _looks_like_title's
    # docstring for why the naive "largest font wins" version breaks.
    by_size = sorted(range(len(lines)), key=lambda i: -lines[i]["size"])
    start = next((i for i in by_size if _looks_like_title(lines[i]["text"])), None)

    # Titles often wrap across 2+ lines, sometimes at a smaller font on the
    # wrapped line (Burger's real PDF: "Replicating Milgram" at 22pt, then
    # "Would People Still Obey Today?" at 16pt) — merge the contiguous run
    # following the anchor line while it's still comfortably title-sized and
    # still looks like real text, not just an exact font-size match.
    # EXTRACT-QUALITY live finding (Asch's real PDF, a badly-scanned 1956
    # journal reprint): OCR font-size estimates on a rough scan can end up
    # nearly uniform across the WHOLE first page — title, byline, intro
    # paragraph, even a footnote — so the ratio/alpha-ratio checks above
    # never see a size or shape drop and the merge runs away, swallowing
    # everything up to the page's actual noise floor into "the title" (and
    # then finding no author line left to scan, since it got eaten too).
    # A real title is short; cap both how much text and how many lines this
    # can merge in, same spirit as _looks_like_title's own length ceiling.
    title_lines: list[str] = []
    if start is not None:
        anchor_size = lines[start]["size"]
        title_lines.append(lines[start]["text"])
        merged_chars = len(lines[start]["text"])
        for line in lines[start + 1 : start + _MAX_TITLE_CONTINUATION_LINES]:
            if line["size"] < anchor_size * _TITLE_CONTINUATION_SIZE_RATIO:
                break
            letters = sum(c.isalpha() for c in line["text"])
            if letters == 0 or letters / len(line["text"]) <= 0.5:
                break
            if merged_chars + len(line["text"]) > _MAX_TITLE_ALPHA_CHARS:
                break
            # A section header is unambiguously recognizable by shape
            # regardless of font size (reusing the same check _split_sections
            # uses) — Asch's real PDF runs the merge straight into "I.
            # Introduction" with no size cue to stop it otherwise. Tried
            # also stopping on "looks like an author name" here first, but
            # that shape is indistinguishable from a Title Case title
            # continuation (DeBERTa's "ENTANGLED ATTENTION", Burger's "Would
            # People Still Obey Today?" both got wrongly cut — confirmed by
            # running the real-file check, not just reasoned through).
            if _HEADER_RE.match(line["text"]):
                break
            # GPT-2's real PDF live finding: its byline ("Alec Radford * 1
            # Jeffrey Wu * 1 Rewon Child 1 ...", one run-on line, footnote
            # digit after every name) sits at 0.69x the title's size — a
            # ratio that lands *between* two real documents' legitimate
            # values (Attention/DeBERTa's real bylines at 0.58x, must
            # reject; Burger's real 2nd title line at 0.73x, must accept),
            # too narrow a gap for a size threshold to reliably separate.
            # A bare digit is the actual tell: it's a footnote/affiliation
            # marker in a byline, and essentially never appears in real
            # title text (same signal _looks_like_author_name's digit
            # check already uses, applied here to stop a merge rather than
            # validate a candidate).
            if any(ch.isdigit() for ch in line["text"]):
                break
            title_lines.append(line["text"])
            merged_chars += len(line["text"])
    title = " ".join(title_lines).strip() or None

    # Multi-line byline collection: a single line was capturing only the
    # first author on multi-column/wrapped bylines (GPT-3-style 30+ author
    # lists). Keep collecting non-blank, non-noise lines until "abstract" or
    # a scan-length safety cap — whichever comes first. A noise line
    # (affiliation/email/footnote) is *skipped*, not a stop condition: live
    # finding (ELECTRA's real PDF) — some bylines interleave one line per
    # author (name, then that author's own affiliation, then their email,
    # repeated), not one name-block followed by a noise block at the end.
    # Stopping at the first noise line there only ever captured the first
    # author. Skipping past noise instead correctly reaches every author's
    # name line in both layouts; _MAX_PREAMBLE_SCAN_LINES bounds how far
    # this can run if "abstract" is never found on its own line.
    authors = None
    if title:
        author_lines = []
        scanned = 0
        for line in lines[start + len(title_lines) :]:
            text = line["text"]
            if not text:
                continue
            low = text.lower()
            # "abstract" heading covers the common case; a section header
            # with no "Abstract" on the page at all (Asch's real PDF goes
            # straight from byline to "I. Introduction") is just as reliable
            # a signal that the preamble/byline region has ended.
            if "abstract" in low or _HEADER_RE.match(text):
                break
            scanned += 1
            if scanned > _MAX_PREAMBLE_SCAN_LINES:
                break
            if _NOISE_LINE_RE.match(text) or len(text) > 200:
                continue
            author_lines.append(text)
            if len(author_lines) >= _MAX_AUTHOR_LINES:
                break
        if author_lines:
            # Split per line, not on the lines joined together — a
            # per-author-block layout has already isolated one name per
            # line by the time noise is filtered out above, and joining
            # first would glue those names together with no delimiter left
            # to split back on. A line that itself lists several
            # comma-separated names (the older shared-byline layout) still
            # splits correctly since the split happens on that line alone.
            # Trailing footnote/affiliation markers (∗§†‡ etc., or a bare
            # digit — DeBERTa's real PDF: "Pengcheng He1") sit directly
            # against the name with no space, so strip those before
            # validating shape — otherwise a real name with a footnote
            # marker reads as "contains a digit" and gets rejected below
            # right alongside the copyright/sentence-fragment garbage this
            # check exists to catch (see _looks_like_author_name).
            authors = []
            for line_text in author_lines:
                for raw in re.split(r",| and ", line_text):
                    candidate = _FOOTNOTE_MARKER_RE.sub("", raw.strip()).strip()
                    if not candidate or _AFFILIATION_TOKEN_RE.search(candidate):
                        continue
                    if not _looks_like_author_name(candidate):
                        continue
                    authors.append(candidate)
            # Live finding (BERT's real PDF): some bylines have no comma/
            # "and" separator at all ("Jacob Devlin Ming-Wei Chang Kenton
            # Lee Kristina Toutanova" as one run-on line) — the split above
            # then yields a single oversized "name". Only kick in when that
            # happened (len == 1) and it's implausibly long for one person's
            # name, so a genuine short comma-less byline is left alone.
            if len(authors) == 1 and len(authors[0].split()) > 4:
                authors = [
                    a for a in _split_comma_less_names(authors[0]) if _looks_like_author_name(a)
                ]
            authors = _drop_repeated_entries(authors)
    return title, authors


def _split_comma_less_names(text: str) -> list[str]:
    """Fallback for comma/and-less bylines — groups consecutive capitalized
    tokens into ~2-word name chunks. Imperfect (a 3-word name like "Jacob R.
    Devlin" would split wrong), but far better than one giant fused string."""
    tokens = text.split()
    names = []
    current: list[str] = []
    for tok in tokens:
        if current and len(current) >= 2 and tok[:1].isupper():
            names.append(" ".join(current))
            current = [tok]
        else:
            current.append(tok)
    if current:
        names.append(" ".join(current))
    return names


def _extract_tables(doc: fitz.Document) -> list[ParsedTable]:
    tables = []
    for page in doc:
        try:
            found = page.find_tables()
        except Exception:
            continue  # older PyMuPDF without table support — skip, don't crash
        for table in found.tables:
            try:
                tables.append(
                    ParsedTable(page_number=page.number + 1, markdown=table.to_markdown())
                )
            except Exception:
                continue
    return tables

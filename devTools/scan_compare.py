"""Does cleaning up scanned pages (scan_enhance.py) help the AI read them? Measured on your own scans.

Put scanned PDFs in a folder, and for a page or two of each, type out exactly what the page says in a text file named after
the PDF and the page: "pump manual.pdf" and "pump manual.p3.txt" for its page 3. Then, from the VIRA folder:

    .venv\\Scripts\\python.exe devTools\\scan_compare.py "C:\\path\\to\\folder"

Each typed page is read by the AI twice, as it is and cleaned up, and compared with what you typed:
- wrong characters: the share of characters the AI got wrong (lower is better);
- numbers missed: numbers on the page (part numbers, quantities, dates) that the AI didn't get exactly right.
These pages are sent to Gemini, as VIRA does when someone asks about a scanned file. Nothing is saved.
"""
import asyncio
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


def _plain(text):
    text = re.sub(r"\[Pages? [\d-]+\]", " ", text)
    return re.sub(r"\s+", " ", text.replace("\t", " ")).strip()


def _distance(a, b):
    """Edits (characters added, removed or changed) that turn a into b."""
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        current = [i]
        for j, y in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (x != y)))
        previous = current
    return previous[-1]


def _numbers(text):
    return re.findall(r"[A-Za-z]*\d[\w./-]*", text)


def score(read, typed):
    """(share of characters wrong, numbers on the page, numbers not read exactly)."""
    read, typed = _plain(read), _plain(typed)
    wrong = _distance(read, typed) / max(1, len(typed))
    found = set(_numbers(read))
    numbers = _numbers(typed)
    return wrong, len(numbers), [n for n in numbers if n not in found]


async def main(folder):
    from dotenv import load_dotenv
    load_dotenv(HERE / ".env")
    import claude_ai
    if not claude_ai.available():
        sys.exit("ANTHROPIC_API_KEY isn't set in .env")
    key = None                                            # VIRA's AI is Claude now (claude_ai.py); no key is passed
    import io
    import base64
    from pypdf import PdfReader, PdfWriter
    import ppt_module as pm
    import scan_enhance
    pairs = []
    for typed in sorted(Path(folder).glob("*.p*.txt")):
        m = re.match(r"(.+)\.p(\d+)\.txt$", typed.name)
        pdf = typed.with_name(m.group(1) + ".pdf") if m else None
        if pdf and pdf.exists():
            pairs.append((pdf, int(m.group(2)), typed.read_text(encoding="utf-8")))
    if not pairs:
        sys.exit('No typed pages found. Name them like "pump manual.p3.txt" next to "pump manual.pdf".')
    totals = {"as it is": [0.0, 0, 0, 0], "cleaned up": [0.0, 0, 0, 0]}      # wrong, numbers, missed, no answer
    print(f"{'page':<42} {'as it is':>22} {'cleaned up':>22}  what was done")
    for pdf, n, typed in pairs:
        data = pdf.read_bytes()
        writer = PdfWriter()
        writer.add_page(PdfReader(io.BytesIO(data)).pages[n - 1])
        single = io.BytesIO()
        writer.write(single)
        [(_, jpeg, done)] = await asyncio.to_thread(scan_enhance.pages, data, [n], True)
        readers = {"as it is": lambda: pm._read_pdf_whole(single.getvalue(), key),
                   "cleaned up": lambda: pm._gemini([{"text": f"[Page {n}]"}, {"inline_data": {"mime_type": "image/jpeg",
                                                     "data": base64.b64encode(jpeg).decode()}}, {"text": pm.SCAN_PROMPT}], key)}
        row = []
        for label, read in readers.items():
            text = await read()
            if not any(ch.isalnum() for ch in text):      # the AI sometimes answers with nothing, as VIRA allows for: once more
                text = await read()
            if not any(ch.isalnum() for ch in text):
                row.append("AI returned nothing")
                totals[label][3] += 1
                continue
            wrong, numbers, missed = score(text, typed)
            totals[label][0] += wrong
            totals[label][1] += numbers
            totals[label][2] += len(missed)
            row.append(f"{wrong:6.1%} wrong, {len(missed)}/{numbers} missed")
        print(f"{(pdf.stem + ' p' + str(n))[:42]:<42} {row[0]:>22} {row[1]:>22}  {', '.join(done) or 'nothing needed'}")
    print()
    for label, (wrong, numbers, missed, empty) in totals.items():
        count = max(1, len(pairs) - empty)
        print(f"{label:<11} average {wrong / count:.1%} of characters wrong; {missed} of {numbers} numbers not read exactly"
              + (f"; no answer on {empty} page{'s' if empty > 1 else ''}" if empty else ""))
    before, after = totals["as it is"], totals["cleaned up"]
    if before[3] or after[3]:
        print("Some pages got no answer, so the two aren't compared on the same pages: run it again.")
        return
    better = after[2] < before[2] or (after[2] == before[2] and after[0] < before[0] * 0.9)
    worse = after[2] > before[2] or after[0] > before[0] * 1.1
    print("\nCleaning up " + ("helped: consider SCAN_ENHANCE=true." if better and not worse else
                              "made it worse: leave SCAN_ENHANCE off." if worse and not better else
                              "made little difference: leave SCAN_ENHANCE off."))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1]))

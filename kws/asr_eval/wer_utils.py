"""Polish WER helpers with numeral normalization (digits <-> Polish number words).

The Polish strings below are functional normalization vocabulary (units like `%` and `°C`
mapped to Polish words, digit-to-Polish-word table for 0–999, and Polish diacritic handling),
not display text or comments.
"""

from __future__ import annotations

import re
import unicodedata

_DIGITS = {
    "0": "zero", "1": "jeden", "2": "dwa", "3": "trzy", "4": "cztery", "5": "pięć",
    "6": "sześć", "7": "siedem", "8": "osiem", "9": "dziewięć", "10": "dziesięć",
    "11": "jedenaście", "12": "dwanaście", "13": "trzynaście", "14": "czternaście",
    "15": "piętnaście", "16": "szesnaście", "17": "siedemnaście", "18": "osiemnaście",
    "19": "dziewiętnaście", "20": "dwadzieścia", "30": "trzydzieści", "40": "czterdzieści",
    "50": "pięćdziesiąt", "60": "sześćdziesiąt", "70": "siedemdziesiąt",
    "80": "osiemdziesiąt", "90": "dziewięćdziesiąt", "100": "sto",
}
_TENS = {20: "dwadzieścia", 30: "trzydzieści", 40: "czterdzieści", 50: "pięćdziesiąt",
         60: "sześćdziesiąt", 70: "siedemdziesiąt", 80: "osiemdziesiąt", 90: "dziewięćdziesiąt"}
_ONES = {1: "jeden", 2: "dwa", 3: "trzy", 4: "cztery", 5: "pięć", 6: "sześć", 7: "siedem",
         8: "osiem", 9: "dziewięć"}
_HUNDREDS = {100: "sto", 200: "dwieście", 300: "trzysta", 400: "czterysta", 500: "pięćset",
             600: "sześćset", 700: "siedemset", 800: "osiemset", 900: "dziewięćset"}


def num_to_pl_words(n: int) -> list[str]:
    """Convert integer 0..999 to Polish number words used for WER normalization."""
    out = []
    if n >= 100:
        h = (n // 100) * 100
        out.append(_HUNDREDS.get(h, str(h)))
        n %= 100
    if n in _DIGITS:
        out.append(_DIGITS[str(n)])
    elif n > 20:
        t, o = (n // 10) * 10, n % 10
        out.append(_TENS[t])
        if o:
            out.append(_ONES[o])
    else:
        out.append(str(n))
    return out


def norm_text(s: str, strip_diacritics: bool = False, numbers_to_words: bool = True) -> str:
    s = s.lower()
    # Normalize unit symbols (percent and degrees) into their Polish spoken word equivalents.
    s = s.replace("°c", " stopni ").replace("°", " stopni ").replace("%", " procent ")
    # Drop special tokens like <|...|>.
    s = re.sub(r"<\|[^|]*\|>", " ", s)
    # Keep letters (including Polish letters), digits, and spaces.
    s = re.sub(r"[^a-ząćęłńóśźż0-9\s]", " ", s)
    toks = []
    for tok in s.split():
        if numbers_to_words and tok.isdigit():
            toks.extend(num_to_pl_words(int(tok)))
        else:
            toks.append(tok)
    out = " ".join(toks)
    if strip_diacritics:
        out = "".join(
            c for c in unicodedata.normalize("NFD", out)
            if unicodedata.category(c) != "Mn"
        )
    return out.strip()


def wer(ref: str, hyp: str, **kw) -> tuple[int, int]:
    """Return (Levenshtein edit distance in words, reference word count) on normalized strings."""
    r = norm_text(ref, **kw).split()
    h = norm_text(hyp, **kw).split()
    n, m = len(r), len(h)
    if n == 0:
        return (0 if m == 0 else m), 0
    prev = list(range(m + 1))
    for i in range(1, n + 1):
        cur = [i] + [0] * m
        ri = r[i - 1]
        for j in range(1, m + 1):
            cost = 0 if ri == h[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[m], n


def summarize_wer(pairs: list[tuple[str, str]]) -> dict:
    """Aggregate WER over `(ref, hyp)` pairs (empty-reference noise items are excluded from WER)."""
    tot_err = tot_words = 0
    tot_err_nd = tot_words_nd = 0
    exact = 0
    for ref, hyp in pairs:
        if ref == "":
            continue
        e, n = wer(ref, hyp)
        ed, nd = wer(ref, hyp, strip_diacritics=True)
        tot_err += e
        tot_words += n
        tot_err_nd += ed
        tot_words_nd += nd
        if norm_text(ref) == norm_text(hyp):
            exact += 1
    n_items = sum(1 for r, _ in pairs if r != "")
    return {
        "n": n_items,
        "wer": round(tot_err / max(1, tot_words), 4),
        "wer_no_diacritics": round(tot_err_nd / max(1, tot_words_nd), 4),
        "exact_norm_match": round(exact / max(1, n_items), 4),
    }

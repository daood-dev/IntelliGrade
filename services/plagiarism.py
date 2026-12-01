"""Offline plagiarism / collusion detection between student answers.

Method: 3-word shingles compared with Jaccard similarity and containment (so a short answer
copied inside a longer one is still caught), plus difflib to find the exact shared passages.
This is a *similarity signal for teacher review*, not proof of misconduct: common phrases,
shared source material or short answers can produce false positives.
"""
import re
from difflib import SequenceMatcher

MIN_WORDS = 8          # answers shorter than this are not compared
SHINGLE = 3            # words per shingle
MAX_WORDS = 3000       # safety cap for very long answers
MIN_BLOCK = 5          # shortest shared passage (in words) that is highlighted
_TOKEN = re.compile(r"\S+")
_STRIP = re.compile(r"[^\w']+", re.UNICODE)


def _tokenize(text):
    tokens = []
    for match in _TOKEN.finditer(text or ""):
        raw = match.group(0)
        tokens.append((raw, _STRIP.sub("", raw.lower())))
    return tokens[:MAX_WORDS]


def _shingles(words):
    if len(words) < SHINGLE:
        return set()
    return {tuple(words[i:i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


def _segments(tokens, flagged):
    """Merge consecutive tokens into [(text, is_shared)] runs for safe template rendering."""
    runs = []
    for index, (raw, _norm) in enumerate(tokens):
        flag = index in flagged
        if runs and runs[-1][1] == flag:
            runs[-1][0].append(raw)
        else:
            runs.append(([raw], flag))
    return [(" ".join(words), flag) for words, flag in runs]


def analyze(text_a, text_b, with_segments=False):
    """Return similarity (0-1), matched word count, top shared snippets and optional highlight segments."""
    tokens_a, tokens_b = _tokenize(text_a), _tokenize(text_b)
    idx_a = [i for i, t in enumerate(tokens_a) if t[1]]
    idx_b = [i for i, t in enumerate(tokens_b) if t[1]]
    words_a = [tokens_a[i][1] for i in idx_a]
    words_b = [tokens_b[i][1] for i in idx_b]
    result = {"score": 0.0, "matched_words": 0, "snippets": []}
    if with_segments:
        result["segments_a"] = _segments(tokens_a, set())
        result["segments_b"] = _segments(tokens_b, set())
    if len(words_a) < MIN_WORDS or len(words_b) < MIN_WORDS:
        return result
    sh_a, sh_b = _shingles(words_a), _shingles(words_b)
    inter = len(sh_a & sh_b)
    union = len(sh_a | sh_b)
    if not inter or not union:
        return result
    jaccard = inter / union
    containment = inter / min(len(sh_a), len(sh_b))
    result["score"] = round(min(1.0, max(jaccard, 0.9 * containment)), 3)

    blocks = [b for b in SequenceMatcher(None, words_a, words_b, autojunk=False).get_matching_blocks()
              if b.size >= MIN_BLOCK]
    result["matched_words"] = sum(b.size for b in blocks)
    for b in sorted(blocks, key=lambda x: -x.size)[:3]:
        result["snippets"].append(" ".join(words_a[b.a:b.a + min(b.size, 30)]))
    if with_segments:
        flag_a, flag_b = set(), set()
        for b in blocks:
            flag_a.update(idx_a[b.a:b.a + b.size])
            flag_b.update(idx_b[b.b:b.b + b.size])
        result["segments_a"] = _segments(tokens_a, flag_a)
        result["segments_b"] = _segments(tokens_b, flag_b)
    return result


def level(score, high=0.70, medium=0.45):
    if score >= high:
        return "high"
    if score >= medium:
        return "medium"
    return "low"

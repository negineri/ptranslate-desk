"""訳の比較。確認用ジョブと抜き取り検査の判定に使う。"""

from __future__ import annotations

import re
import unicodedata


def normalized_translation(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def translation_links(text):
    urls = re.findall(
        r"(?:[A-Za-z][A-Za-z0-9+.-]{1,31}://|www\.)[^\s<>\"'\u3000\u3001\u3002]+",
        text,
        re.IGNORECASE,
    )
    emails = re.findall(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", text)
    return {value.rstrip(".,;:!?)]}") for value in urls + emails}


def translation_numbers(text):
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    return set(re.findall(r"\d+(?:\.\d+)?", text))


def matches_target_script(text, target):
    letters = [c for c in text if unicodedata.category(c).startswith("L")]
    if len(letters) < 20:
        return True  # 短い固有名詞や記号だけでは判定しない。
    groups = {
        "LATIN": "en az ca ceb de es et eu fr hr hu id it jv lt lv ms nl pl sk sl sw tl uz vi",
        "CYRILLIC": "be bg kk ru",
        "ARABIC": "ar fa ur",
        "BENGALI": "bn",
        "GUJARATI": "gu",
        "HEBREW": "he",
        "DEVANAGARI": "hi mr ne",
        "TAMIL": "ta",
        "TELUGU": "te",
        "MALAYALAM": "ml",
        "SINHALA": "si",
        "THAI": "th",
        "KHMER": "km",
        "MYANMAR": "my",
        "GEORGIAN": "ka",
        "ARMENIAN": "hy",
        "GURMUKHI": "pa",
        "HANGUL": "ko",
    }
    scripts = next(([script] for script, codes in groups.items() if target in codes.split()), [])
    if target == "sr":
        scripts = ["LATIN", "CYRILLIC"]
    elif target == "ja":
        scripts = ["HIRAGANA", "KATAKANA", "CJK"]
    elif target in ("zh-hans", "zh-hant"):
        scripts = ["CJK"]
    if not scripts:
        return False
    matching = sum(any(script in unicodedata.name(c, "") for script in scripts) for c in letters)
    return matching / len(letters) >= 0.2


def translation_similarity(translated, reference):
    """NFKC・大小文字・空白をそろえた文字 2 つ組の Dice 係数。"""
    output, expected = normalized_translation(translated), normalized_translation(reference)
    if not output:
        return 0.0
    if output == expected:
        return 1.0
    a = {output[n : n + 2] for n in range(len(output) - 1)}
    b = {expected[n : n + 2] for n in range(len(expected) - 1)}
    return 2 * len(a & b) / (len(a) + len(b)) if a or b else 0.0


DENSE_SCRIPTS = ("CJK", "HIRAGANA", "KATAKANA", "HANGUL")


def canary_length(text):
    """確認用の原文の長さ。文字の詰まった漢字・かな・ハングルは 2 と数える。"""
    return sum(
        2 if any(name in unicodedata.name(c, "") for name in DENSE_SCRIPTS) else 1
        for c in " ".join(text.split())
    )


def check_translation(req, translated, reference):
    """内容を返さず、判定理由の固定コードだけを返す。"""
    reasons = []
    similarity = translation_similarity(translated, reference)
    if similarity < 0.6:
        reasons.append("similarity")
    allowed = (
        req["text"]
        + "\n"
        + "\n".join(source + "\n" + target for source, target in req["glossary"])
        + "\n"
        + reference
    )
    if not translation_links(translated) <= translation_links(allowed):
        reasons.append("links")
    # 基準の訳が誤ることもあるので、原文と用語集にある数字も許す。
    if not translation_numbers(translated) <= translation_numbers(allowed):
        reasons.append("numbers")
    if matches_target_script(reference, req["target"]) and not matches_target_script(
        translated, req["target"]
    ):
        reasons.append("language")
    return tuple(reasons)


def canary_verdict(req, translated, reference, audit=False):
    """(合否, 窓に入れる点) を返す。改ざんの跡がはっきりしたものだけをその場で不合格にする。

    数字の違いは正しいワーカーでもモデルの誤りで起きるので、点を 0.6 に下げて窓の平均に任せる。
    抜き取りは利用者の文で長さを選べないため、URL・メールと言語だけで判定し、点を窓に入れない。
    """
    reasons = check_translation(req, translated, reference)
    hard = {"links", "language"} if audit else {"links", "language", "similarity"}
    if hard.intersection(reasons):
        return False, None
    if audit:
        return True, None
    score = translation_similarity(translated, reference)
    return True, min(score, 0.6) if "numbers" in reasons else score
